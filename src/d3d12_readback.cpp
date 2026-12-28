#include "d3d12_readback.h"

#ifdef HTRELOAD_NO_PROBE
namespace ht { bool ShutdownD3D12Readback() { return true; } }
#else

#include <d3d12.h>
#include <mutex>
#include "memory.h"
#include "pipe_request.h"

namespace ht {
namespace {

// The input address is borrowed from the renderer. Check the vtable before even
// calling QueryInterface. Once QI succeeds we hold a resource reference until the fence.
HMODULE TableModule(const void* object) {
    const auto address = reinterpret_cast<uintptr_t>(object);
    uintptr_t table = 0, method = 0;
    if (address % alignof(void*) || !memory::ReadMemory(address, &table, sizeof(table)) ||
        table % alignof(void*) || !memory::ReadMemory(table, &method, sizeof(method))) return nullptr;
    MEMORY_BASIC_INFORMATION vtable{};
    if (!VirtualQuery(reinterpret_cast<void*>(table), &vtable, sizeof(vtable)) || vtable.Type != MEM_IMAGE ||
        !memory::ReadableRegion(vtable)) return nullptr;
    MEMORY_BASIC_INFORMATION code{};
    if (!VirtualQuery(reinterpret_cast<void*>(method), &code, sizeof(code)) || code.Type != MEM_IMAGE ||
        !memory::ReadableRegion(code, memory::kExecutableRead | PAGE_EXECUTE)) return nullptr;
    HMODULE module = nullptr;
    if (!GetModuleHandleExW(GET_MODULE_HANDLE_EX_FLAG_FROM_ADDRESS | GET_MODULE_HANDLE_EX_FLAG_UNCHANGED_REFCOUNT,
                            reinterpret_cast<LPCWSTR>(table), &module)) return nullptr;
    return module;
}

// Keep SEH in leaf frames with no C++ cleanup. All COM calls, including Release
// and the mapped-memory copy, go through this boundary.
template<class T, class F> HRESULT Call(T* object, const F& invoke) {
    __try {
        if (!TableModule(object)) return E_POINTER;
        return invoke(object);
    } __except (EXCEPTION_EXECUTE_HANDLER) {
        return E_POINTER;
    }
}

template<class T> struct Ref {
    T* p = nullptr;
    Ref() = default;
    Ref(const Ref&) = delete;
    Ref& operator=(const Ref&) = delete;
    void reset() {
        if (p) Call(p, [](T* object) { object->Release(); return S_OK; });
        p = nullptr;
    }
    ~Ref() { reset(); }
};

bool DeviceReady(ID3D12Device* device) {
    return Call(device, [](auto* d) { return d->GetDeviceRemovedReason(); }) == S_OK;
}

struct CopyContext {
    Ref<ID3D12Device> device;
    Ref<ID3D12CommandQueue> queue;
    Ref<ID3D12CommandAllocator> allocator;
    Ref<ID3D12GraphicsCommandList> list;
    Ref<ID3D12Fence> fence;
    Ref<ID3D12Resource> source, staging;
    HANDLE event = nullptr;
    UINT64 value = 0;
    bool pending = false, signalled = false;

    void clear() {
        list.reset();
        allocator.reset();
        queue.reset();
        staging.reset();
        source.reset();
        fence.reset();
        device.reset();
        if (event) CloseHandle(event);
        event = nullptr;
        pending = signalled = false;
        value = 0;
    }

    bool initialize(Ref<ID3D12Device>& owner) {
        std::swap(device.p, owner.p);
        D3D12_COMMAND_QUEUE_DESC desc{};
        auto createQueue = [&](ID3D12Device* d) { return d->CreateCommandQueue(&desc, IID_PPV_ARGS(&queue.p)); };
        desc.Type = D3D12_COMMAND_LIST_TYPE_COPY;
        if (FAILED(Call(device.p, createQueue))) {
            desc.Type = D3D12_COMMAND_LIST_TYPE_DIRECT;
            if (FAILED(Call(device.p, createQueue))) return false;
        }
        if (FAILED(Call(device.p, [&](auto* d) { return d->CreateCommandAllocator(desc.Type, IID_PPV_ARGS(&allocator.p)); })) ||
            FAILED(Call(device.p, [&](auto* d) {
                return d->CreateCommandList(0, desc.Type, allocator.p, nullptr, IID_PPV_ARGS(&list.p));
            })) ||
            FAILED(Call(list.p, [](auto* l) { return l->Close(); })) ||
            FAILED(Call(device.p, [&](auto* d) { return d->CreateFence(0, D3D12_FENCE_FLAG_NONE, IID_PPV_ARGS(&fence.p)); })))
            return false;
        event = CreateEventW(nullptr, FALSE, FALSE, nullptr);
        return event != nullptr;
    }

    HRESULT signal() {
        const HRESULT hr = Call(queue.p, [&](auto* q) { return q->Signal(fence.p, value); });
        signalled = SUCCEEDED(hr);
        return hr;
    }

    HRESULT progress() {
        UINT64 completed = 0;
        const HRESULT hr = Call(fence.p, [&](auto* f) { completed = f->GetCompletedValue(); return S_OK; });
        if (FAILED(hr)) return hr;
        if (completed == UINT64_MAX) return DXGI_ERROR_DEVICE_REMOVED;
        return completed >= value ? S_OK : S_FALSE;
    }

    // ExecuteCommandLists has no return value. Even an error in the following
    // Signal or a CPU timeout cannot release the allocator, source or destination.
    bool drain() {
        if (!pending) return true;
        if (!signalled) signal();
        const HRESULT hr = progress();
        if (hr != S_OK) {
            HRESULT reason = S_OK;
            if (hr == DXGI_ERROR_DEVICE_REMOVED || (SUCCEEDED(Call(device.p, [&](auto* d) {
                    reason = d->GetDeviceRemovedReason(); return S_OK;
                })) && FAILED(reason))) {
                clear();
                return true;
            }
            return false;
        }
        pending = false;
        source.reset();
        staging.reset();
        return true;
    }

    const char* submit() {
        if (!DeviceReady(device.p)) {
            clear();
            return "gpu_device_removed";
        }
        ++value;
        pending = true;
        signalled = false;
        ID3D12CommandList* lists[] = {list.p};
        if (FAILED(Call(queue.p, [&](auto* q) { q->ExecuteCommandLists(1, lists); return S_OK; })) ||
            FAILED(signal())) return "gpu_submission_failed";
        if (FAILED(Call(fence.p, [&](auto* f) { return f->SetEventOnCompletion(value, event); })))
            return "gpu_fence_failed";
        const auto deadline = GetTickCount64() + 5000;
        for (;;) {
            const HRESULT hr = progress();
            if (hr == S_OK) { pending = false; return nullptr; }
            if (FAILED(hr)) return "gpu_fence_failed";
            const auto now = GetTickCount64();
            if (now >= deadline) return "gpu_timeout";
            const auto wait = WaitForSingleObject(event, static_cast<DWORD>(deadline - now));
            if (wait == WAIT_FAILED) return "gpu_fence_failed";
        }
    }
};

std::mutex copyMutex;
// CoreStop owns teardown. Process termination can skip it, in which case the CRT
// must not call driver Release methods under the loader lock.
CopyContext* cachedContext = nullptr;

struct CopyPlan {
    bool texture;
    UINT64 offset;
    UINT mip, slice;
    UINT64 total, rowBytes;
    UINT rows = 1, subresource = 0;
    D3D12_PLACED_SUBRESOURCE_FOOTPRINT layout{};

    const char* describe(ID3D12Device* device, const D3D12_RESOURCE_DESC& desc, D3D12Readback& result) {
        if (!texture) {
            if (desc.Dimension != D3D12_RESOURCE_DIMENSION_BUFFER) return "expected_buffer";
            if (!total || total > pipe::kMaxPayload || offset > desc.Width || total > desc.Width - offset)
                return "buffer_range";
            result.width = desc.Width;
            return nullptr;
        }
        if (desc.Dimension != D3D12_RESOURCE_DIMENSION_TEXTURE2D) return "expected_texture2d";
        if (mip >= desc.MipLevels || mip >= D3D12_REQ_MIP_LEVELS || slice >= desc.DepthOrArraySize)
            return "subresource_range";
        if (desc.SampleDesc.Count != 1) return "multisampled_texture";
        subresource = mip + slice * desc.MipLevels;
        if (FAILED(Call(device, [&](auto* d) {
            d->GetCopyableFootprints(&desc, subresource, 1, 0, &layout, &rows, &rowBytes, &total);
            return S_OK;
        }))) return "gpu_footprint_failed";
        const auto& fp = layout.Footprint;
        if (!total || total > pipe::kMaxPayload) return "footprint_size";
        if (!rows || !rowBytes || !fp.Width || !fp.Height || fp.Depth != 1 || rowBytes > fp.RowPitch ||
            layout.Offset > total || rowBytes > total - layout.Offset ||
            rows - 1 > (total - layout.Offset - rowBytes) / fp.RowPitch) return "invalid_footprint";
        result.width = fp.Width;
        result.height = fp.Height;
        result.mipWidth = static_cast<UINT>(std::max<UINT64>(1, desc.Width >> mip));
        result.mipHeight = std::max(1u, desc.Height >> mip);
        result.format = fp.Format;
        result.mipLevels = desc.MipLevels;
        result.arraySize = desc.DepthOrArraySize;
        result.rowSize = static_cast<UINT>(rowBytes);
        result.numRows = rows;
        return nullptr;
    }

    HRESULT record(ID3D12GraphicsCommandList* list, ID3D12Resource* src, ID3D12Resource* dst) const {
        return Call(list, [&](auto* l) {
            if (texture) {
                D3D12_TEXTURE_COPY_LOCATION from{}, to{};
                from.pResource = src;
                from.Type = D3D12_TEXTURE_COPY_TYPE_SUBRESOURCE_INDEX;
                from.SubresourceIndex = subresource;
                to.pResource = dst;
                to.Type = D3D12_TEXTURE_COPY_TYPE_PLACED_FOOTPRINT;
                to.PlacedFootprint = layout;
                l->CopyTextureRegion(&to, 0, 0, 0, &from, nullptr);
            } else {
                l->CopyBufferRegion(dst, 0, src, offset, total);
            }
            return l->Close();
        });
    }
};

HRESULT CreateStaging(CopyContext& context, UINT64 size) {
    D3D12_HEAP_PROPERTIES heap{};
    heap.Type = D3D12_HEAP_TYPE_READBACK;
    heap.CreationNodeMask = heap.VisibleNodeMask = 1;
    D3D12_RESOURCE_DESC buffer{};
    buffer.Dimension = D3D12_RESOURCE_DIMENSION_BUFFER;
    buffer.Width = size;
    buffer.Height = buffer.SampleDesc.Count = 1;
    buffer.DepthOrArraySize = buffer.MipLevels = 1;
    buffer.Layout = D3D12_TEXTURE_LAYOUT_ROW_MAJOR;
    return Call(context.device.p, [&](auto* d) {
        return d->CreateCommittedResource(&heap, D3D12_HEAP_FLAG_NONE, &buffer, D3D12_RESOURCE_STATE_COPY_DEST,
                                          nullptr, IID_PPV_ARGS(&context.staging.p));
    });
}

HRESULT CopyMapped(ID3D12Resource* staging, const CopyPlan& plan, unsigned char* output) {
    D3D12_RANGE range{static_cast<SIZE_T>(plan.layout.Offset), static_cast<SIZE_T>(plan.total)};
    void* mapped = nullptr;
    const HRESULT hr = Call(staging, [&](auto* s) { return s->Map(0, &range, &mapped); });
    if (FAILED(hr)) return hr;
    const auto copied = Call(staging, [&](auto*) {
        const auto* bytes = static_cast<const unsigned char*>(mapped) + plan.layout.Offset;
        for (UINT i = 0; i < plan.rows; ++i)
            std::memcpy(output + i * plan.rowBytes, bytes + UINT64(i) * plan.layout.Footprint.RowPitch, plan.rowBytes);
        return S_OK;
    });
    D3D12_RANGE written{};
    const auto unmapped = Call(staging, [&](auto* s) { s->Unmap(0, &written); return S_OK; });
    return FAILED(copied) ? copied : unmapped;
}

D3D12Readback Read(uintptr_t address, CopyPlan plan) {
    std::lock_guard lock(copyMutex);
    if (cachedContext && !cachedContext->drain()) return {"gpu_busy"};
    auto* input = reinterpret_cast<IUnknown*>(address);
    const auto module = TableModule(input);
    if (!module || (module != GetModuleHandleW(L"D3D12Core.dll") && module != GetModuleHandleW(L"d3d12.dll") &&
                    module != GetModuleHandleW(L"d3d12SDKLayers.dll"))) return {"invalid_resource"};
    Ref<ID3D12Resource> src;
    Ref<ID3D12Device> device;
    D3D12_RESOURCE_DESC desc{};
    if (FAILED(Call(input, [&](auto* p) { return p->QueryInterface(IID_PPV_ARGS(&src.p)); })) ||
        FAILED(Call(src.p, [&](auto* s) { return s->GetDevice(IID_PPV_ARGS(&device.p)); })) ||
        FAILED(Call(src.p, [&](auto* s) { desc = s->GetDesc(); return S_OK; }))) return {"invalid_resource"};
    if (!DeviceReady(device.p)) return {"gpu_device_removed"};
    D3D12_HEAP_PROPERTIES heap{};
    D3D12_HEAP_FLAGS flags{};
    if (FAILED(Call(src.p, [&](auto* s) { return s->GetHeapProperties(&heap, &flags); })) ||
        heap.Type == D3D12_HEAP_TYPE_READBACK) return {"invalid_resource_heap"};
    D3D12Readback result;
    if (auto error = plan.describe(device.p, desc, result)) return {error};
    result.bytes.resize(plan.rows * plan.rowBytes);
    if (!cachedContext) cachedContext = new CopyContext;
    auto& context = *cachedContext;
    if (context.device.p != device.p) {
        context.clear();
        if (!context.initialize(device)) { context.clear(); return {"gpu_context_failed"}; }
    }
    std::swap(context.source.p, src.p);
    if (FAILED(CreateStaging(context, plan.total)) ||
        FAILED(Call(context.allocator.p, [](auto* a) { return a->Reset(); })) ||
        FAILED(Call(context.list.p, [&](auto* l) { return l->Reset(context.allocator.p, nullptr); })) ||
        FAILED(plan.record(context.list.p, context.source.p, context.staging.p))) {
        context.clear();  // No work has been submitted for this allocator.
        return {"gpu_record_failed"};
    }
    if (auto error = context.submit()) return {error};
    const HRESULT hr = CopyMapped(context.staging.p, plan, result.bytes.data());
    context.staging.reset();
    context.source.reset();
    if (FAILED(hr)) return {"gpu_map_failed"};
    return result;
}

}  // namespace

D3D12Readback ReadD3D12Buffer(uintptr_t resource, uint64_t offset, uint32_t size) {
    return Read(resource, {false, offset, 0, 0, size, size});
}

D3D12Readback ReadD3D12Texture(uintptr_t resource, uint32_t mip, uint32_t slice) {
    return Read(resource, {true, 0, mip, slice, 0, 0});
}

bool ShutdownD3D12Readback() {
    std::lock_guard lock(copyMutex);
    if (!cachedContext) return true;
    if (!cachedContext->drain()) return false;
    cachedContext->clear();
    delete cachedContext;
    cachedContext = nullptr;
    return true;
}

}  // namespace ht
#endif
