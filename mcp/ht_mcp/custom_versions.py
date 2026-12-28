"""Compare the live FCustomVersion registry with stock UE 5.6.1."""

from .pipe_client import PipeError, UnreadableError
from .ue_reader import LayoutError


# UE 5.6.1 CL 44394996. GUID words and LatestVersion from the local stock
# runtime and plugin source. An unknown GUID may also belong to an optional plugin.
VANILLA_UE56 = {
    "45641511-102F-42BB-A6EF-181D6C442CAC": ("AnimNextStateTreeCustomVersion", 1),
    "AF43A65D-7FD3-4947-9873-3E8ED9C1BB05": ("AnimObjectVersion", 15),
    "29E575DD-E0A3-4627-9D10-D276232CDCEA": ("AnimPhysObjectVersion", 17),
    "2EB5FDBD-01AC-4D10-8136-F38F3393A5DA": ("AnimationCustomVersion", 5),
    "717F9EE7-E9B0-493A-88B3-91321B388107": ("AssetRegistryVersion", 21),
    "82E77C4E-3323-43A5-B46B-13C597310DF3": ("AudioSynesthesiaCustomVersion", 0),
    "0DF73D61-A23F-47EA-B727-89E90C41499A": ("AutomationObjectVersion", 1),
    "68D13BF9-63C3-48C8-B9E7-87CF22329F39": ("AvaOutlinerVersion", 5),
    "D3B4C40C-D15A-4DA1-ADF2-5940B2C65167": ("AvaSequenceVersion", 2),
    "B0D832E4-1F89-4F0D-ACCF-7EB736FD4AA2": ("BlueprintsObjectVersion", 10),
    "E1C64328-A22C-4D53-A36C-8E866417BD8C": ("BuildObjectVersion", 0),
    "76A52329-0923-45B5-98AE-D841CF2F6AD8": ("ChaosClothConfigCustomVersion", 5),
    "5FBC6907-55C8-40AE-8E67-F1845EFFF13F": ("ChaosClothSharedConfigCustomVersion", 1),
    "B2E18506-4273-CFC2-A54E-F4BB758BBA07": ("CineCameraObjectVersion", 1),
    "9950B70E-B41A-4E17-BBCC-FA0D57817FD6": ("ClothConfigNvCustomVersion", 1),
    "FB680AF2-59EF-4BA3-BAA8-19B573C8443D": ("ClothingAssetCustomVersion", 2),
    "0925477B-763D-4001-9D91-D6730B75B411": ("CommonCustomVersion", 1),
    "4CEF9221-470E-D43A-7E60-3D8C16995726": ("ComposureCustomVersion", 1),
    "6304A3E7-0059-4F59-8CFC-21BD7721FD4E": ("ComputeFrameworkObjectVersion", 0),
    "A7820CFB-20A7-4359-8C54-2C149623CF50": ("ControlRigObjectVersion", 38),
    "375EC13C-06E4-48FB-B500-84F0262A717E": ("CoreObjectVersion", 4),
    "A26D36AE-2693-5388-A8C5-CB962B95B4AF": ("CurveExpressionCustomVersion", 2),
    "04E74488-4BAC-8717-BBB1-869439F8F3CE": ("CustomExportVersion", 0),
    "C1270312-AB73-0B1E-0B1E-C74571C70F73": ("CustomizableObjectCustomVersion", 90),
    "C1270312-AB73-0B1E-0B1E-C790917A7105": ("CustomizableObjectPopulationCustomVersion", 0),
    "6C3BE9C2-4D81-8685-4D93-ABAE9AF3C0BA": ("DMXControlConsoleMainStreamObjectVersion", 1),
    "75A7B683-4F4C-7E28-DDE5-488585323940": ("DMXPixelMappingMainStreamObjectVersion", 7),
    "94662356-4DAE-92AC-ABF8-BE9819FE8C2F": ("DMXProtocolObjectVersion", 2),
    "75A7B683-4F4C-7E28-DDE5-488585323939": ("DMXRuntimeMainStreamObjectVersion", 12),
    "9DE7BD98-67D4-45B2-8C0E-9D73FDE1E367": ("DNAAssetCustomVersion", 0),
    "174F1F0B-B4C6-45A5-B13F-2EE8D0FB917D": ("DestructionObjectVersion", 10),
    "06C4F6DC-F518-B974-87B0-C096E3855B05": ("DisplayClusterCustomVersion", 1),
    "02AA05D1-AF1A-4366-9201-7933729C6419": ("DisplayClusterICVFXCameraCustomVersion", 1),
    "FCF57AFC-5076-4285-B9A9-E660FFA02D34": ("DynamicMaterialModelEditorOnlyDataVersion", 1),
    "E4B068ED-F494-42E9-A231-DA0B2E46BB41": ("EditorObjectVersion", 40),
    "9DFFBCD6-494F-0158-E221-12823C92A888": ("EnterpriseObjectVersion", 11),
    "35F94A83-E258-406C-A318-09F59610247C": ("ExternalPhysicsCustomObjectVersion", 41),
    "B68FC16E-8B1B-42E2-B453-215C058844FE": ("ExternalPhysicsMaterialCustomObjectVersion", 1),
    "430C4D19-7154-4970-8769-9B69DF90B0E5": ("FoliageCustomVersion", 15),
    "601D1886-AC64-4F84-AA16-D3DE0DEAC7D6": ("FortniteMainBranchObjectVersion", 207),
    "B69D2E47-E2A8-4003-BF77-18A492C4D899": ("FortniteMainInterchangePipelineObjectVersion", 1),
    "E7086368-6B23-4C58-8439-1B7016265E91": ("FortniteReleaseBranchCustomObjectVersion", 17),
    "5B4C06B7-2463-4AF8-805B-BF70CDF5D0DD": ("FortniteSeasonBranchObjectVersion", 13),
    "8DBC2C5B-54A7-43E0-A768-FCBB7DA29060": ("FortniteValkyrieBranchObjectVersion", 8),
    "CFFC743F-43B0-4480-9391-14DF171D2073": ("FrameworkObjectVersion", 37),
    "FB64E148-2E28-4BF7-A911-77591FE5C6CE": ("GenePoolAssetCustomVersion", 0),
    "6EACA3D4-40EC-4CC1-B786-8BED09428FC5": ("GeometryObjectVersion", 3),
    "F6DFBB78-BB50-A0E4-4018-B84D60CBAF23": ("IKRigObjectVersion", 6),
    "A6EBC74A-3BAD-46B8-AA30-D6B27D58EA25": ("InstancedActorsCustomVersion", 0),
    "8652A554-966A-466C-9FD7-1C6DD61B1ADB": ("LensFileObjectVersion", 1),
    "AB965196-45D8-08FC-B7D7-228D78AD569E": ("LiveLinkCustomVersion", 1),
    "C2A15278-BFE7-4AFE-6C17-90FF531DF755": ("LoadTimesObjectVersion", 1),
    "23D9FD27-4F6A-0FDF-EA05-54807D4B3AB0": ("MLDeformerObjectVersion", 3),
    "6F0ED827-A609-4895-9C91-998D90180EA4": ("MediaFrameworkObjectVersion", 2),
    "0C5DB848-0217-57CE-0C42-843E0CA16973": ("MetaHumanCharacterCustomVersion", 1),
    "9A529652-B6F7-85F7-4B86-8FB5744F83E3": ("MetaHumanCoreCustomVersion", 1),
    "3AC07C3C-19FF-4731-98C5-432B43B241B5": ("MetaHumanIdentityCustomVersion", 0),
    "B02B49B5-BB20-44E9-A304-32B752E40360": ("MobileObjectVersion", 3),
    "81A1B2B3-AF12-7711-E211-B0B21D235409": ("MovieRenderPipelineCoreObjectVersion", 1),
    "30D58BE3-95EA-4282-A6E3-B159D8EBB06A": ("NaniteResearchStreamObjectVersion", 1),
    "BA926256-6C79-47C4-96D1-E4F4CE985342": ("NearestNeighborModelCustomVersion", 2),
    "A4E4105C-59A1-49B5-A7C5-40C4547EDFEE": ("NetworkingObjectVersion", 0),
    "FCF57AFA-5076-4283-B9A9-E658FFA02D32": ("NiagaraCustomVersion", 92),
    "F2AED0AC-9AFE-416F-8664-AA7FFA26D6FC": ("NiagaraObjectVersion", 1),
    "39C831C9-5AE6-47DC-9A44-9C173E1C8E7C": ("OnlineObjectVersion", 0),
    "93EDE1AA-10CA-7375-4DF9-8A2849B157A0": ("OptimusObjectVersion", 14),
    "612FBE52-DA53-400B-910D-4F919FB1857C": ("OverlappingVerticesCustomVersion", 1),
    "2763920D-0F78-4B39-986E-4BB3A88D666D": ("PCGCustomVersion", 25),
    "11310AED-2E55-4D61-AF67-9AA3C5A1082C": ("PaperCustomVersion", 17),
    "4A56EB40-10F5-11DC-92D3-347EB2C96AE7": ("ParticleSystemCustomVersion", 3),
    "E68A5C1A-42C3-CA0D-B014-41B228C1F2DD": ("PhysicsControlObjectVersion", 20),
    "78F01B33-EBEA-4F98-B9B4-84EACCB95AA2": ("PhysicsObjectVersion", 20),
    "6631380F-2D4D-43E0-8009-CF276956A95A": ("PlatformObjectVersion", 0),
    "AAFE32BD-5395-4C14-B66A-5E251032D1DD": ("ProceduralFoliageCustomVersion", 1),
    "5579F886-933A-4C1F-83BA-087B6361B92F": ("RecomputeTangentCustomVersion", 2),
    "6B266CEC-1EC7-4B8F-A30B-E4D90942FC07": ("ReflectionCaptureObjectVersion", 1),
    "FA0C4D22-6D36-415E-937F-159FB7814F35": ("RegionAffiliationAssetCustomVersion", 0),
    "9C54D522-A826-4FBE-9421-074661B482D0": ("ReleaseObjectVersion", 44),
    "83E2C5C2-364D-11EB-90A9-3CDFFB2CA371": ("RemoteControlObjectVersion", 7),
    "077636E9-4411-9FD9-2647-7F9D0A7E9F6E": ("RemoteControlProtocolDMXObjectVersion", 1),
    "12F88B9F-8875-4AFC-A67C-D90C383ABD29": ("RenderingObjectVersion", 49),
    "DC49959B-53C0-4DE7-9156-EA885E7C5D39": ("RigVMObjectVersion", 18),
    "867597A5-4927-91B6-3FDA-CDB060344667": ("RivermaxMediaVersion", 0),
    "7B5AE74C-D270-4C10-A958-57980B212A5A": ("SequencerObjectVersion", 13),
    "B6E31B1C-D29F-11EC-857E-9F856F9970E2": ("ShapeComponentCustomVersion", 1),
    "D78A4A00-E858-4697-BAA8-19B5487D46B4": ("SkeletalMeshCustomVersion", 18),
    "79D25301-47AF-41F8-ADCF-10E797415C16": ("SoundSubmixCustomVersion", 2),
    "28E21331-501F-4723-8110-FA64EA10DA1E": ("StateTreeCustomVersion", 18),
    "60C4F0DE-8B26-4C34-AA93-72015DFF09CC": ("StateTreeInstanceStorageCustomVersion", 1),
    "84F72F2E-4181-C255-2672-1CB537DFB222": ("TG_CustomVersion", 3),
    "697DD581-E64F-41AB-AA4A-51ECBEB7B628": ("UE5MainStreamObjectVersion", 121),
    "D89B5E42-24BD-4D46-8412-ACA8DF641779": ("UE5ReleaseStreamObjectVersion", 56),
    "59DA5D52-1232-4948-B878-597870B8E98B": ("UE5SpecialProjectStreamObjectVersion", 9),
    "D7296918-1DD6-4BDD-9DE2-64A83CC13884": ("VRObjectVersion", 3),
    "24BB7AF3-5646-4F83-1F2F-2DC249AD96FF": ("VariantManagerObjectVersion", 5),
    "64F58936-FD1B-42BA-BA96-7289D5D0FA4E": ("VirtualProductionObjectVersion", 1),
    "40D2FBA7-4B48-4CE5-B038-5A75884E499E": ("WaterCustomVersion", 8),
    "2C28AC22-15CF-46FE-BD19-F011652A3C05": ("WorldConditionCustomVersion", 1),
    "1ED048F4-2F2E-4C68-89D0-53A4F18F102D": ("WorldSettingCustomVersion", 1),
    "A6FC0560-45B8-3348-D0E5-E18A3129CD45": ("ZoneShapeCustomVersion", 1),
}

# Alternate names refer to the same keys. A friendly name alone never establishes identity.
ALIASES = {
    "BuildObjectVersion": "BuildSettingsVersion",
    "FortniteReleaseBranchCustomObjectVersion": "FortniteReleaseBranchObjectVersion",
    "UE5SpecialProjectStreamObjectVersion": "UE5PrivateFrostyStreamObjectVersion",
}


def inspect_custom_versions(ue_reader, include_vanilla=False, refresh=False):
    reply = ue_reader.client.ue_custom_versions(refresh=refresh)
    if not reply["ok"]:
        raise PipeError(reply.get("error", "custom version registry unavailable"))

    names = None
    if reply.get("hasFriendlyName", True) and any("friendlyNameComparison" in v for v in reply["versions"]):
        try:
            ue_reader.prepare(refresh=refresh)
            names = ue_reader.names
        except (LayoutError, UnreadableError):
            pass
        except PipeError as exc:
            # Version comparison is useful even before the object globals are initialized.
            if str(exc) not in {"not_found", "UE globals unavailable"}:
                raise

    custom, diffs, matched = [], [], []
    for item in reply["versions"]:
        guid, version = item["guid"].upper(), item["version"]
        friendly = None
        if names is not None and "friendlyNameComparison" in item:
            try:
                friendly = names.decode(item["friendlyNameComparison"], item.get("friendlyNameNumber", 0))
            except (LayoutError, UnreadableError, UnicodeError):
                pass
        entry = dict(guid=guid, version=version, friendly_name=friendly,
                     reference_count=item.get("referenceCount"), validator=item.get("validator"))
        reference = VANILLA_UE56.get(guid)
        if reference is None:
            custom.append(entry)
            continue
        name, expected = reference
        entry["name"] = name
        if name in ALIASES:
            entry["alias"] = ALIASES[name]
        if version == expected:
            matched.append(entry)
        else:
            diffs.append(dict(entry, expected_ue56=expected, actual=version, delta=version - expected))

    result = dict(reference_engine="5.6.1", reference_count=len(VANILLA_UE56),
                  file_version=reply.get("fileVersion"), product_version=reply.get("productVersion"),
                  table_address=reply["tableAddress"], stride=reply["stride"], total_count=len(reply["versions"]),
                  custom_guids=custom, version_diffs=diffs, matched_vanilla_count=len(matched))
    if "fileVersionString" in reply:
        result["file_version_string"] = reply["fileVersionString"]
    if include_vanilla:
        result["matched_vanilla"] = matched
    return result
