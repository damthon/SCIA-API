"""
scia_bootstrap.py — Pilotage de SCIA Engineer depuis Python via l'OpenAPI + l'ADM.

Exemple complet et autonome :
    - poutre isostatique de 3 m, section rectangulaire 300x300 en beton C30/37
    - appuis : articulation a gauche, appui simple a droite
    - charges : poids propre + charge repartie de 10 kN/m
    - lancement du calcul dans SCIA Engineer et extraction des efforts internes

Prerequis :
    - Windows, SCIA Engineer 21.1+ installe et lance au moins une fois
    - module de licence ESA1929 (ADM API / OpenAPI) actif
    - Python 64 bits, `pip install pythonnet` (pandas optionnel)
    - AUCUN processus ESA.exe / SciaTools.AdmToAdm.Hub*.exe en cours d'execution

Verification du resultat : pour la charge variable seule, le moment maximal
attendu vaut q*L^2/8 = 10 * 3^2 / 8 = 11,25 kNm (soit 11250 Nm, l'API renvoie
des unites SI).
"""

from __future__ import annotations

import os
import subprocess
import sys
import winreg
from pathlib import Path

# Les assemblies SCIA ciblent le .NET Framework : on force ce runtime avant clr.
os.environ.setdefault("PYTHONNET_RUNTIME", "netfx")

import clr  # noqa: E402

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
# Laisser None pour une detection automatique de la version installee,
# ou forcer une valeur, par exemple "25.0".
SCIA_VERSION: str | None = None

# Mettre a False pour lancer SCIA Engineer sans interface (mode batch).
SHOW_SCIA_WINDOW = True


# ---------------------------------------------------------------------------
# 1. Localisation de l'installation SCIA Engineer
# ---------------------------------------------------------------------------
def detect_scia_version() -> str:
    """Retourne la version SCIA la plus recente declaree dans le registre."""
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\SCIA\ESA") as key:
        versions = []
        index = 0
        while True:
            try:
                versions.append(winreg.EnumKey(key, index))
            except OSError:
                break
            index += 1
    if not versions:
        raise RuntimeError(
            "Aucune version de SCIA Engineer dans HKCU\\Software\\SCIA\\ESA. "
            "Lancez SCIA Engineer une fois manuellement, puis relancez ce script."
        )

    def sort_key(version: str):
        return [int(part) if part.isdigit() else 0 for part in version.split(".")]

    return sorted(versions, key=sort_key)[-1]


def scia_folders(version: str) -> tuple[Path, Path]:
    """Retourne (dossier d'installation, dossier temporaire) de SCIA Engineer."""
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                        rf"Software\SCIA\ESA\{version}\Admin\Dir") as key:
        install_dir = Path(winreg.QueryValueEx(key, "SYSTEM")[0])
        temp_dir = Path(winreg.QueryValueEx(key, "Temp")[0])
    return install_dir, temp_dir


VERSION = SCIA_VERSION or detect_scia_version()
INSTALL_DIR, TEMP_DIR = scia_folders(VERSION)
OPENAPI_DIR = INSTALL_DIR / "OpenAPI_dll"

print(f"[scia] version   : {VERSION}")
print(f"[scia] install   : {INSTALL_DIR}")
print(f"[scia] temporaire: {TEMP_DIR}")

if not OPENAPI_DIR.is_dir():
    raise FileNotFoundError(
        f"Dossier OpenAPI_dll absent de {INSTALL_DIR}. "
        "L'OpenAPI n'est peut-etre pas installee avec cette version."
    )

sys.path += [str(INSTALL_DIR), str(OPENAPI_DIR)]


# ---------------------------------------------------------------------------
# 2. Chargement des assemblies .NET
# ---------------------------------------------------------------------------
def load_assemblies() -> None:
    """Charge SCIA.OpenAPI.dll puis l'integralite du dossier OpenAPI_dll.

    Les noms d'assemblies changent d'une version a l'autre (ModelExchanger et
    SciaTools sont eclates en .Contracts / .Implementation / .Integration /
    .Models), on charge donc le dossier entier plutot que des noms figes.
    """
    for folder in (INSTALL_DIR, OPENAPI_DIR):
        if (folder / "SCIA.OpenAPI.dll").is_file():
            clr.AddReference(str(folder / "SCIA.OpenAPI.dll"))
            break
    else:
        raise FileNotFoundError(f"SCIA.OpenAPI.dll introuvable sous {INSTALL_DIR}")

    loaded = skipped = 0
    for dll in sorted(OPENAPI_DIR.glob("*.dll")):
        try:
            clr.AddReference(str(dll))
            loaded += 1
        except Exception:
            skipped += 1  # DLL natives ou deja chargees : sans consequence
    print(f"[dll] {loaded} assemblies chargees, {skipped} ignorees")


load_assemblies()

import System  # noqa: E402
import ModelExchanger.AnalysisDataModel as adm  # noqa: E402
import CSInfrastructure as cs  # noqa: E402
import UnitsNet  # noqa: E402
from SCIA.OpenAPI import Environment as SciaEnvironment  # noqa: E402
from SCIA.OpenAPI import SaveMode as ProjectSaveMode  # noqa: E402
from SCIA.OpenAPI import ApiGuid as SciaApiGuid  # noqa: E402
import SCIA.OpenAPI.Utils as SciaUtils  # noqa: E402
import SCIA.OpenAPI.Results as SciaResults  # noqa: E402

try:
    from SciaTools.Kernel.ModelExchangerExtension.Models.Exchange import AdmChangeStatus
except ImportError:  # nom d'assembly different selon la version
    AdmChangeStatus = None


def check_adm_namespaces() -> None:
    """Echoue tout de suite, avec un message clair, si une assembly manque."""
    for path in ("Models.AnalysisModel",
                 "Contracts.IAnalysisModelService",
                 "Integration.Bootstrapper.AnalysisDataModelBootstrapper",
                 "Libraries.StructuralMaterial",
                 "Libraries.StructuralParametricCrossSection",
                 "StructuralElements.StructuralPointConnection",
                 "StructuralElements.StructuralCurveMember",
                 "StructuralElements.StructuralPointSupport",
                 "Loads.StructuralLoadCase",
                 "Subtypes.Curve"):
        obj = adm
        for part in path.split("."):
            obj = getattr(obj, part, None)
            if obj is None:
                raise ImportError(f"Namespace ADM inaccessible : adm.{path}")
    print("[ok] namespaces ADM accessibles")


check_adm_namespaces()


# ---------------------------------------------------------------------------
# 3. Helpers
# ---------------------------------------------------------------------------
def warn_if_scia_running() -> None:
    """L'OpenAPI echoue si une instance de SCIA tourne deja : on previent."""
    try:
        output = subprocess.run(["tasklist"], capture_output=True, text=True,
                                timeout=15).stdout.lower()
    except Exception:
        return
    for process in ("esa.exe", "sciatools.admtoadm.hubserver.exe",
                    "sciatools.admtoadm.hubclient.exe"):
        if process in output:
            print(f"[!] {process} tourne deja - fermez-le avant de continuer "
                  f"(taskkill /IM {process} /F)")


def mm(value: float):
    """Longueur en millimetres."""
    return UnitsNet.Length(value, UnitsNet.Units.LengthUnit.Millimeter)


def net_list(dotnet_type, items):
    """Construit une System.Collections.Generic.List<T> depuis un iterable Python."""
    lst = System.Collections.Generic.List[dotnet_type]()
    for item in items:
        lst.Add(item)
    return lst


def get_obj(adm_model, name: str):
    """Retrouve un objet ADM par son nom."""
    return next((it for it in adm_model if it.Name == name), None)


def rigid(unit_type):
    constraint = adm.Subtypes.Constraint[System.Nullable[unit_type]]()
    constraint.Type = adm.Enums.ConstraintType.Rigid
    return constraint


def free(unit_type):
    constraint = adm.Subtypes.Constraint[System.Nullable[unit_type]]()
    constraint.Type = adm.Enums.ConstraintType.Free
    return constraint


def set_enum(obj, prop_name: str, member: str) -> None:
    """Affecte obj.<prop_name> = <member> en resolvant l'enum par reflexion.

    Evite de dependre de Results64Enums.dll, absente de certaines versions.
    """
    prop = obj.GetType().GetProperty(prop_name)
    if prop is None:
        raise AttributeError(f"Propriete inconnue : {prop_name}")
    prop.SetValue(obj, System.Enum.Parse(prop.PropertyType, member))


# ---------------------------------------------------------------------------
# 4. Construction du modele ADM
# ---------------------------------------------------------------------------
def build_model():
    """Construit le modele analytique. L'ordre d'ajout compte : un objet ne
    peut referencer que des objets deja presents dans le modele."""
    adm_model = adm.Models.AnalysisModel()
    bootstrapper = adm.Integration.Bootstrapper.AnalysisDataModelBootstrapper()
    scope = bootstrapper.CreateThreadedScope()
    service = scope.GetService[adm.Contracts.IAnalysisModelService]()

    try:
        # --- en-tete du modele
        info = adm.ModelInformation(System.Guid.NewGuid(), "DemoModelInfo")
        info.NationalCode = adm.Enums.NationalCode.EC_Standard_EN
        info.SourceApplication = "pySciaApi"
        info.LastUpdate = System.DateTime.Now
        service.AddItemToModel(adm_model, info)

        # --- materiau
        material = adm.Libraries.StructuralMaterial(
            System.Guid.NewGuid(), "C30/37", adm.Enums.MaterialType.Concrete, "C30/37")
        service.AddItemToModel(adm_model, material)

        # --- section parametrique 300 x 300
        cross_section = adm.Libraries.StructuralParametricCrossSection(
            System.Guid.NewGuid(),
            "rect_300x300",
            material,
            adm.Enums.ProfileLibraryId.Rectangle,
            net_list(UnitsNet.Length, [mm(300), mm(300)]),
        )
        service.AddItemToModel(adm_model, cross_section)

        # --- noeuds
        for index, (x, y, z) in enumerate([(0, 0, 0), (3000, 0, 0)], start=1):
            node = adm.StructuralElements.StructuralPointConnection(
                System.Guid.NewGuid(), f"n{index}", mm(x), mm(y), mm(z))
            service.AddItemToModel(adm_model, node)

        # --- poutre n1 -> n2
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

        # --- appuis
        force_per_length = UnitsNet.ForcePerLength
        rotational = UnitsNet.RotationalStiffness

        support_1 = adm.StructuralElements.StructuralPointSupport(
            System.Guid.NewGuid(), "support_1", get_obj(adm_model, "n1"))
        support_1.TranslationX = rigid(force_per_length)
        support_1.TranslationY = rigid(force_per_length)
        support_1.TranslationZ = rigid(force_per_length)
        support_1.RotationX = rigid(rotational)
        support_1.RotationY = free(rotational)      # rotule autour de Y
        support_1.RotationZ = rigid(rotational)
        service.AddItemToModel(adm_model, support_1)

        support_2 = adm.StructuralElements.StructuralPointSupport(
            System.Guid.NewGuid(), "support_2", get_obj(adm_model, "n2"))
        support_2.TranslationX = free(force_per_length)
        support_2.TranslationY = free(force_per_length)
        support_2.TranslationZ = rigid(force_per_length)
        support_2.RotationX = free(rotational)
        support_2.RotationY = free(rotational)
        support_2.RotationZ = free(rotational)
        service.AddItemToModel(adm_model, support_2)

        # --- groupe de charges
        load_group = adm.Loads.StructuralLoadGroup(
            System.Guid.NewGuid(), "lg_permanent", adm.Enums.LoadGroupType.Permanent)
        load_group.Relation = adm.Enums.Relation.Standard
        load_group.Load = cs.FlexibleEnum[adm.Enums.Load](adm.Enums.Load.Domestic)
        service.AddItemToModel(adm_model, load_group)

        # --- cas de charge
        self_weight = adm.Loads.StructuralLoadCase(
            System.Guid.NewGuid(), "self_weight", adm.Enums.ActionType.Permanent,
            load_group, adm.Enums.LoadCaseType.SelfWeight)
        self_weight.Description = "poids propre"
        service.AddItemToModel(adm_model, self_weight)

        variable = adm.Loads.StructuralLoadCase(
            System.Guid.NewGuid(), "variable_load_case", adm.Enums.ActionType.Permanent,
            load_group, adm.Enums.LoadCaseType.Standard)
        variable.Description = "charge repartie"
        service.AddItemToModel(adm_model, variable)

        # --- charge repartie -10 kN/m suivant Z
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

        # --- combinaison ELU 1.35 G + 1.5 Q
        combination_data = net_list(adm.Subtypes.StructuralLoadCombinationData, [
            adm.Subtypes.StructuralLoadCombinationData(self_weight, 1.35, 1.0),
            adm.Subtypes.StructuralLoadCombinationData(variable, 1.5, 1.0),
        ])
        combination = adm.Loads.StructuralLoadCombination(
            System.Guid.NewGuid(), "combination_1",
            adm.Enums.LoadCaseCombinationCategory.UltimateLimitState, combination_data)
        combination.Description = "ELU"
        combination.Type = adm.Enums.LoadCaseCombinationType.Linear
        service.AddItemToModel(adm_model, combination)

        service.ValidateModel(adm_model)
        print("[ok] modele ADM construit et valide")
    finally:
        scope.Dispose()

    return adm_model


# ---------------------------------------------------------------------------
# 5. Transfert vers SCIA, calcul et resultats
# ---------------------------------------------------------------------------
def push_model(proj, adm_model) -> None:
    """Injecte les objets ADM dans le projet SCIA puis rafraichit le modele."""
    errors = 0
    for element in adm_model:
        result = proj.Model.CreateAdmObject(element)
        status = result.PartialAddResult.Status
        ok = (status == AdmChangeStatus.Ok if AdmChangeStatus is not None
              else str(status) == "Ok")
        if not ok:
            errors += 1
            print(f"[ADM] {element.Name} : {result.PartialAddResult.Errors}")
    proj.Model.RefreshModel_ToSCIAEngineer()
    print(f"[ok] modele transfere vers SCIA Engineer ({errors} erreur(s))")


def read_beam_forces(rapi, adm_model, beam_name: str, load_case_name: str) -> dict:
    """Retourne {grandeur: [valeurs]} pour les efforts internes d'une poutre."""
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
    """Affiche le tableau de resultats, avec pandas s'il est disponible."""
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
        gui_mode = (SciaEnvironment.GuiMode.ShowWindowShow if SHOW_SCIA_WINDOW
                    else SciaEnvironment.GuiMode.ShowWindowHide)
        env.RunSCIAEngineer(gui_mode)
        print("[ok] SCIA Engineer demarre")

        template_path = SciaUtils.SciaFileGetter().PrepareBasicEmptyFile(str(TEMP_DIR))
        proj = env.OpenProject(str(template_path))
        print(f"[ok] projet ouvert : {template_path}")

        push_model(proj, adm_model)

        print("[..] calcul en cours")
        proj.RunCalculation()

        rapi = proj.Model.InitializeResultsAPI()
        if rapi is None:
            raise RuntimeError(
                "Aucun resultat disponible. Verifiez que le calcul s'est termine "
                "sans erreur dans SCIA Engineer."
            )

        print("\n=== Efforts internes - beam_1 - charge repartie (unites SI : N, Nm) ===")
        show(read_beam_forces(rapi, adm_model, "beam_1", "variable_load_case"))
    finally:
        if proj is not None:
            proj.CloseProject(ProjectSaveMode.SaveChangesNo)
        env.Dispose()
        print("[ok] environnement libere")


if __name__ == "__main__":
    main()
