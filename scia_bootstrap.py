"""
scia_bootstrap.py — Chargement d'un modele ADM dans SCIA Engineer via Python.

Workflow :
  1. python scia_bootstrap.py          → charge le modele dans SCIA
  2. Dans SCIA : Calculation → Run     → lancer le calcul manuellement
  3. Appuyer Entree dans le script     → extraire et afficher les resultats

Exemple : poutre isostatique 3 m, section 300x300 C30/37, 10 kN/m.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
import winreg
from pathlib import Path

os.environ.setdefault("PYTHONNET_RUNTIME", "netfx")
import clr  # noqa: E402

SCIA_VERSION = "25.0"
SHOW_SCIA_WINDOW = True

# --- Localisation SCIA
with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                    rf"Software\SCIA\ESA\{SCIA_VERSION}\Admin\Dir") as key:
    INSTALL_DIR = Path(winreg.QueryValueEx(key, "SYSTEM")[0])
    TEMP_DIR = Path(winreg.QueryValueEx(key, "Temp")[0])

OPENAPI_DIR = INSTALL_DIR / "OpenAPI_dll"
sys.path += [str(INSTALL_DIR), str(OPENAPI_DIR)]


def load_assemblies() -> None:
    """Charge les DLL SCIA."""
    for folder in (INSTALL_DIR, OPENAPI_DIR):
        if (folder / "SCIA.OpenAPI.dll").is_file():
            clr.AddReference(str(folder / "SCIA.OpenAPI.dll"))
            break
    else:
        raise FileNotFoundError(f"SCIA.OpenAPI.dll introuvable sous {INSTALL_DIR}")

    loaded, skipped = 0, 0
    for dll in sorted(OPENAPI_DIR.glob("*.dll")):
        try:
            clr.AddReference(str(dll))
            loaded += 1
        except Exception:
            skipped += 1
    print(f"[dll] {loaded} assemblies chargees, {skipped} ignorees")


load_assemblies()

import System  # type: ignore # noqa: E402
import ModelExchanger.AnalysisDataModel as adm  # type: ignore # noqa: E402
import CSInfrastructure as cs  # type: ignore # noqa: E402
import UnitsNet  # type: ignore # noqa: E402
from SCIA.OpenAPI import Environment as SciaEnvironment  # type: ignore # noqa: E402
from SCIA.OpenAPI import SaveMode as ProjectSaveMode  # type: ignore # noqa: E402
from SCIA.OpenAPI import ApiGuid as SciaApiGuid  # type: ignore # noqa: E402
import SCIA.OpenAPI.Utils as SciaUtils  # type: ignore # noqa: E402
import SCIA.OpenAPI.Results as SciaResults  # type: ignore # noqa: E402

try:
    from SciaTools.Kernel.ModelExchangerExtension.Models.Exchange import AdmChangeStatus  # type: ignore
except ImportError:
    AdmChangeStatus = None

# --- Verifier les namespaces
for _path in ("Models.AnalysisModel",
              "Contracts.IAnalysisModelService",
              "Integration.Bootstrapper.AnalysisDataModelBootstrapper",
              "Libraries.StructuralMaterial",
              "StructuralElements.StructuralPointConnection",
              "Loads.StructuralLoadCase"):
    _obj = adm
    for _part in _path.split("."):
        _obj = getattr(_obj, _part, None)
        if _obj is None:
            raise ImportError(f"Namespace ADM inaccessible : adm.{_path}")
print("[ok] namespaces ADM accessibles")


# --- Helpers
def warn_if_scia_running() -> None:
    try:
        output = subprocess.run(["tasklist"], capture_output=True, text=True,
                                timeout=15).stdout.lower()
    except Exception:
        return
    for process in ("esa.exe", "sciatools.admtoadm.hubserver.exe",
                    "sciatools.admtoadm.hubclient.exe"):
        if process in output:
            print(f"[!] {process} tourne deja")


def mm(value: float):
    return UnitsNet.Length(value, UnitsNet.Units.LengthUnit.Millimeter)


def net_list(dotnet_type, items):
    lst = System.Collections.Generic.List[dotnet_type]()
    for item in items:
        lst.Add(item)
    return lst


def get_obj(adm_model, name: str):
    return next((it for it in adm_model if it.Name == name), None)


def rigid(unit_type):
    c = adm.Subtypes.Constraint[System.Nullable[unit_type]]()
    c.Type = adm.Enums.ConstraintType.Rigid
    return c


def free(unit_type):
    c = adm.Subtypes.Constraint[System.Nullable[unit_type]]()
    c.Type = adm.Enums.ConstraintType.Free
    return c


def set_enum(obj, prop_name: str, member: str) -> None:
    prop = obj.GetType().GetProperty(prop_name)
    if prop is None:
        raise AttributeError(f"Propriete inconnue : {prop_name}")
    prop.SetValue(obj, System.Enum.Parse(prop.PropertyType, member))


# --- Construction du modele ADM
def build_model():
    adm_model = adm.Models.AnalysisModel()
    bootstrapper = adm.Integration.Bootstrapper.AnalysisDataModelBootstrapper()
    scope = bootstrapper.CreateThreadedScope()
    service = scope.GetService[adm.Contracts.IAnalysisModelService]()

    try:
        info = adm.ModelInformation(System.Guid.NewGuid(), "DemoModelInfo")
        info.NationalCode = adm.Enums.NationalCode.EC_Standard_EN
        info.SourceApplication = "pySciaApi"
        info.LastUpdate = System.DateTime.Now
        service.AddItemToModel(adm_model, info)

        material = adm.Libraries.StructuralMaterial(
            System.Guid.NewGuid(), "C30/37", adm.Enums.MaterialType.Concrete, "C30/37")
        service.AddItemToModel(adm_model, material)

        cross_section = adm.Libraries.StructuralParametricCrossSection(
            System.Guid.NewGuid(),
            "rect_300x300",
            material,
            adm.Enums.ProfileLibraryId.Rectangle,
            net_list(UnitsNet.Length, [mm(300), mm(300)]),
        )
        service.AddItemToModel(adm_model, cross_section)

        for i, (x, y, z) in enumerate([(0, 0, 0), (3000, 0, 0)], start=1):
            node = adm.StructuralElements.StructuralPointConnection(
                System.Guid.NewGuid(), f"n{i}", mm(x), mm(y), mm(z))
            service.AddItemToModel(adm_model, node)

        node_type = adm.StructuralElements.StructuralPointConnection
        line = adm.Subtypes.Curve[node_type](
            adm.Enums.CurveGeometricalShape.Line,
            net_list(node_type, [get_obj(adm_model, "n1"), get_obj(adm_model, "n2")]),
        )
        beam = adm.StructuralElements.StructuralCurveMember(
            System.Guid.NewGuid(),
            "beam_1",
            net_list(adm.Subtypes.Curve[node_type], [line]),
            cross_section,
        )
        service.AddItemToModel(adm_model, beam)

        fpl, rs = UnitsNet.ForcePerLength, UnitsNet.RotationalStiffness

        s1 = adm.StructuralElements.StructuralPointSupport(
            System.Guid.NewGuid(), "support_1", get_obj(adm_model, "n1"))
        s1.TranslationX, s1.TranslationY, s1.TranslationZ = rigid(fpl), rigid(fpl), rigid(fpl)
        s1.RotationX, s1.RotationY, s1.RotationZ = rigid(rs), free(rs), rigid(rs)
        service.AddItemToModel(adm_model, s1)

        s2 = adm.StructuralElements.StructuralPointSupport(
            System.Guid.NewGuid(), "support_2", get_obj(adm_model, "n2"))
        s2.TranslationX, s2.TranslationY, s2.TranslationZ = free(fpl), free(fpl), rigid(fpl)
        s2.RotationX, s2.RotationY, s2.RotationZ = free(rs), free(rs), free(rs)
        service.AddItemToModel(adm_model, s2)

        load_group = adm.Loads.StructuralLoadGroup(
            System.Guid.NewGuid(), "lg_permanent", adm.Enums.LoadGroupType.Permanent)
        load_group.Relation = adm.Enums.Relation.Standard
        load_group.Load = cs.FlexibleEnum[adm.Enums.Load](adm.Enums.Load.Domestic)
        service.AddItemToModel(adm_model, load_group)

        self_weight = adm.Loads.StructuralLoadCase(
            System.Guid.NewGuid(), "self_weight", adm.Enums.ActionType.Permanent,
            load_group, adm.Enums.LoadCaseType.SelfWeight)
        service.AddItemToModel(adm_model, self_weight)

        variable = adm.Loads.StructuralLoadCase(
            System.Guid.NewGuid(), "variable_load_case", adm.Enums.ActionType.Permanent,
            load_group, adm.Enums.LoadCaseType.Standard)
        service.AddItemToModel(adm_model, variable)

        beam_ref_type = adm.StructuralReferences.Curves.CurveStructuralReferenceOnBeam
        load = adm.Loads.StructuralCurveAction[beam_ref_type](
            System.Guid.NewGuid(),
            "uniform_load_beam_1",
            adm.Enums.CurveForceAction.OnBeam,
            UnitsNet.ForcePerLength(-10, UnitsNet.Units.ForcePerLengthUnit.KilonewtonPerMeter),
            variable,
            beam_ref_type(beam),
        )
        load.Direction = adm.Enums.ActionDirection.Z
        service.AddItemToModel(adm_model, load)

        combination_data = net_list(adm.Subtypes.StructuralLoadCombinationData, [
            adm.Subtypes.StructuralLoadCombinationData(self_weight, 1.35, 1.0),
            adm.Subtypes.StructuralLoadCombinationData(variable, 1.5, 1.0),
        ])
        combination = adm.Loads.StructuralLoadCombination(
            System.Guid.NewGuid(), "combination_1",
            adm.Enums.LoadCaseCombinationCategory.UltimateLimitState, combination_data)
        combination.Type = adm.Enums.LoadCaseCombinationType.Linear
        service.AddItemToModel(adm_model, combination)

        service.ValidateModel(adm_model)
        print("[ok] modele ADM construit et valide")
    finally:
        scope.Dispose()

    return adm_model


def push_model(proj, adm_model) -> None:
    errors = 0
    for element in adm_model:
        result = proj.Model.CreateAdmObject(element)
        status = result.PartialAddResult.Status
        ok = (status == AdmChangeStatus.Ok if AdmChangeStatus is not None
              else str(status) == "Ok")
        if not ok:
            errors += 1
    proj.Model.RefreshModel_ToSCIAEngineer()
    print(f"[ok] modele transfere ({errors} erreur(s))")


def read_beam_forces(rapi, adm_model, beam_name: str, load_case_name: str) -> dict:
    key = SciaResults.ResultKey()
    key.CaseId = SciaApiGuid(get_obj(adm_model, load_case_name).Id)
    key.EntityName = beam_name
    set_enum(key, "CaseType", "eDsElementType_LoadCase")
    set_enum(key, "EntityType", "eDsElementType_Beam")
    set_enum(key, "Dimension", "eDim_1D")
    set_enum(key, "ResultType", "eFemBeamInnerForces")
    set_enum(key, "CoordSystem", "eCoordSys_Local")

    result = rapi.LoadResult(key)
    if result is None:
        raise RuntimeError(f"Aucun resultat pour {beam_name} / {load_case_name}")

    sections = result.GetSectionCount()
    data = {"position": [result.GetSectionPosX(i) for i in range(sections)]}
    for magnitude in range(result.GetMagnitudesCount()):
        name = result.GetMagnitudeName(magnitude)
        data[name] = [result.GetValue(magnitude, i) for i in range(sections)]
    return data


def show(data: dict) -> None:
    try:
        import pandas as pd
        print(pd.DataFrame(data).to_string(index=False))
    except ImportError:
        headers = list(data)
        print(" | ".join(f"{h:>14}" for h in headers))
        for row in zip(*data.values()):
            print(" | ".join(f"{v:>14.3f}" for v in row))


def main() -> None:
    warn_if_scia_running()
    adm_model = build_model()

    env = SciaEnvironment(str(INSTALL_DIR), str(TEMP_DIR), "1.0.0.0")
    proj = None
    try:
        env.RunSCIAEngineer(SciaEnvironment.GuiMode.ShowWindowShow)
        print("[ok] SCIA Engineer demarre")

        template_path = SciaUtils.SciaFileGetter().PrepareBasicEmptyFile(str(TEMP_DIR))
        proj = env.OpenProject(str(template_path))
        print(f"[ok] projet ouvert")

        push_model(proj, adm_model)

        print("\n" + "="*70)
        print("MANUEL : Dans SCIA, lancer le calcul")
        print("  Menu : Calculation → Run")
        print("  (ou raccourci : Ctrl+Shift+U)")
        print("="*70)
        input("\nAppuyez sur ENTREE quand le calcul est termine...")

        print("\n[..] extraction des resultats...")
        time.sleep(1)
        rapi = proj.Model.InitializeResultsAPI()

        if rapi is None:
            print("[!] Pas de resultats disponibles")
            print("[!] Verifiez que le calcul s'est bien deroule dans SCIA")
            return

        print("\n=== Efforts internes - beam_1 - charge repartie (N, Nm) ===")
        show(read_beam_forces(rapi, adm_model, "beam_1", "variable_load_case"))
        print("\n[ok] succes !")
    finally:
        if proj is not None:
            try:
                proj.CloseProject(ProjectSaveMode.SaveChangesNo)
            except Exception:
                pass


if __name__ == "__main__":
    main()
