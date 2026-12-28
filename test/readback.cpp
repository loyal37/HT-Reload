// Check the exporter readback against real D3D12 resources on the software adapter.
// Run separately from the host so that ordinary watcher tests need no graphics runtime.
#include <windows.h>
#include <d3d12.h>
#include <dxgi1_4.h>
#include <wrl/client.h>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <string>
#include "d3d12_readback.h"

#define CHECK(test) do { if (!(test)) { std::fprintf(stderr, "Readback test failed at line %d: %s\n", __LINE__, #test); std::exit(1); } } while (false)

int main() {
    using Microsoft::WRL::ComPtr;
    ComPtr<IDXGIFactory4> factory;
    ComPtr<IDXGIAdapter> warp;
    ComPtr<ID3D12Device> device;
    CHECK(SUCCEEDED(CreateDXGIFactory1(IID_PPV_ARGS(&factory))));
    CHECK(SUCCEEDED(factory->EnumWarpAdapter(IID_PPV_ARGS(&warp))));
    CHECK(SUCCEEDED(D3D12CreateDevice(warp.Get(), D3D_FEATURE_LEVEL_11_0, IID_PPV_ARGS(&device))));
    ComPtr<ID3D12CommandQueue> queue;
    ComPtr<ID3D12CommandAllocator> allocator;
    ComPtr<ID3D12GraphicsCommandList> list;
    D3D12_COMMAND_QUEUE_DESC q{};
    q.Type = D3D12_COMMAND_LIST_TYPE_DIRECT;
    CHECK(SUCCEEDED(device->CreateCommandQueue(&q, IID_PPV_ARGS(&queue))));
    CHECK(SUCCEEDED(device->CreateCommandAllocator(q.Type, IID_PPV_ARGS(&allocator))));
    CHECK(SUCCEEDED(device->CreateCommandList(0, q.Type, allocator.Get(), nullptr, IID_PPV_ARGS(&list))));
    auto create = [&](D3D12_HEAP_TYPE type, const D3D12_RESOURCE_DESC& desc, D3D12_RESOURCE_STATES state) {
        D3D12_HEAP_PROPERTIES heap{};
        heap.Type = type;
        heap.CreationNodeMask = heap.VisibleNodeMask = 1;
        ComPtr<ID3D12Resource> resource;
        CHECK(SUCCEEDED(device->CreateCommittedResource(&heap, D3D12_HEAP_FLAG_NONE, &desc, state, nullptr,
                                                        IID_PPV_ARGS(&resource))));
        return resource;
    };
    D3D12_RESOURCE_DESC buf{};
    buf.Dimension = D3D12_RESOURCE_DIMENSION_BUFFER;
    buf.Layout = D3D12_TEXTURE_LAYOUT_ROW_MAJOR;
    buf.Height = buf.SampleDesc.Count = 1;
    buf.DepthOrArraySize = buf.MipLevels = 1;
    buf.Width = (64u << 20) + 13;  // A range starting at 13 fills the entire allowed response.
    auto buffer = create(D3D12_HEAP_TYPE_DEFAULT, buf, D3D12_RESOURCE_STATE_COPY_DEST);
    std::string known(buf.Width, '\0');
    for (size_t i = 0; i < known.size(); ++i) known[i] = static_cast<char>((i * 31 + i / 251) & 255);

    D3D12_RESOURCE_DESC tex{};
    tex.Dimension = D3D12_RESOURCE_DIMENSION_TEXTURE2D;
    tex.Width = tex.Height = 16;
    tex.MipLevels = tex.DepthOrArraySize = 2;
    tex.Format = DXGI_FORMAT_R8G8B8A8_UNORM;
    tex.SampleDesc.Count = 1;
    auto texture = create(D3D12_HEAP_TYPE_DEFAULT, tex, D3D12_RESOURCE_STATE_COPY_DEST);
    D3D12_PLACED_SUBRESOURCE_FOOTPRINT fps[4]{};
    const UINT64 base = (buf.Width + 511) & ~UINT64(511);
    UINT64 textureBytes = 0;
    device->GetCopyableFootprints(&tex, 0, 4, base, fps, nullptr, nullptr, &textureBytes);
    buf.Width = base + textureBytes;
    auto upload = create(D3D12_HEAP_TYPE_UPLOAD, buf, D3D12_RESOURCE_STATE_GENERIC_READ);
    D3D12_RANGE empty{};
    void* mapped = nullptr;
    CHECK(SUCCEEDED(upload->Map(0, &empty, &mapped)));
    std::memcpy(mapped, known.data(), known.size());
    list->CopyBufferRegion(buffer.Get(), 0, upload.Get(), 0, known.size());
    std::string pixels[4];
    for (UINT s = 0; s < 4; ++s) {
        const auto& fp = fps[s];
        for (UINT y = 0; y < fp.Footprint.Height; ++y) {
            std::string row;
            for (UINT x = 0; x < fp.Footprint.Width; ++x) {
                row += static_cast<char>(x * 13);
                row += static_cast<char>(y * 11);
                row += static_cast<char>(s * 61);
                row += static_cast<char>(255 - x - y);
            }
            std::memcpy(static_cast<char*>(mapped) + fp.Offset + y * fp.Footprint.RowPitch, row.data(), row.size());
            pixels[s] += row;
        }
        D3D12_TEXTURE_COPY_LOCATION from{}, to{};
        from.pResource = upload.Get();
        from.Type = D3D12_TEXTURE_COPY_TYPE_PLACED_FOOTPRINT;
        from.PlacedFootprint = fp;
        to.pResource = texture.Get();
        to.Type = D3D12_TEXTURE_COPY_TYPE_SUBRESOURCE_INDEX;
        to.SubresourceIndex = s;
        list->CopyTextureRegion(&to, 0, 0, 0, &from, nullptr);
    }
    upload->Unmap(0, nullptr);
    auto transition = [&](ID3D12Resource* resource, D3D12_RESOURCE_STATES before, D3D12_RESOURCE_STATES after) {
        D3D12_RESOURCE_BARRIER barrier{};
        barrier.Type = D3D12_RESOURCE_BARRIER_TYPE_TRANSITION;
        barrier.Transition = {resource, D3D12_RESOURCE_BARRIER_ALL_SUBRESOURCES, before, after};
        list->ResourceBarrier(1, &barrier);
    };
    transition(buffer.Get(), D3D12_RESOURCE_STATE_COPY_DEST, D3D12_RESOURCE_STATE_COMMON);
    transition(texture.Get(), D3D12_RESOURCE_STATE_COPY_DEST, D3D12_RESOURCE_STATE_PIXEL_SHADER_RESOURCE);
    transition(texture.Get(), D3D12_RESOURCE_STATE_PIXEL_SHADER_RESOURCE, D3D12_RESOURCE_STATE_COMMON);
    CHECK(SUCCEEDED(list->Close()));
    ID3D12CommandList* lists[] = {list.Get()};
    queue->ExecuteCommandLists(1, lists);
    ComPtr<ID3D12Fence> fence;
    CHECK(SUCCEEDED(device->CreateFence(0, D3D12_FENCE_FLAG_NONE, IID_PPV_ARGS(&fence))));
    HANDLE done = CreateEventW(nullptr, FALSE, FALSE, nullptr);
    CHECK(done && SUCCEEDED(queue->Signal(fence.Get(), 1)) && SUCCEEDED(fence->SetEventOnCompletion(1, done)));
    CHECK(WaitForSingleObject(done, 5000) == WAIT_OBJECT_0);

    CloseHandle(done);
    auto vb = reinterpret_cast<uintptr_t>(buffer.Get());
    auto image = reinterpret_cast<uintptr_t>(texture.Get());
    const auto bytes = ht::ReadD3D12Buffer(vb, 13, static_cast<uint32_t>(known.size() - 13));
    CHECK(!bytes.error && bytes.bytes.size() == known.size() - 13);
    CHECK(std::memcmp(bytes.bytes.data(), known.data() + 13, bytes.bytes.size()) == 0);
    for (UINT s = 0; s < 4; ++s) {
        const auto mip = ht::ReadD3D12Texture(image, s % 2, s / 2);
        CHECK(!mip.error && mip.bytes.size() == pixels[s].size());
        CHECK(mip.width == fps[s].Footprint.Width && mip.height == fps[s].Footprint.Height);
        CHECK(mip.format == static_cast<uint32_t>(tex.Format) && mip.rowSize == mip.width * 4);
        CHECK(!std::memcmp(mip.bytes.data(), pixels[s].data(), pixels[s].size()));
    }
    CHECK(ht::ReadD3D12Texture(image, 2, 0).error);
    CHECK(ht::ReadD3D12Texture(vb, 0, 0).error);
    CHECK(ht::ReadD3D12Buffer(vb, UINT64_MAX, 1).error);
    CHECK(ht::ShutdownD3D12Readback());
    std::puts("D3D12 WARP passed: 64 MiB buffer, two mips, two slices and invalid ranges");
}
