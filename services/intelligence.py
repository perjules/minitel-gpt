"""Machine-wide dial; locked local persistence, no UART/GPIO."""
import json
import logging
import math
import re
from dataclasses import asdict, dataclass
from pathlib import Path

from . import config_store, mistral_settings, model_catalogue

LEVELS = (1, 3, 5, 7, 9, 11)
LABELS = {1: "ÉCONOMIQUE", 3: "SIMPLE", 5: "NORMAL", 7: "AVANCÉ", 9: "MAXIMUM", 11: "DÉBRIDÉ"}
ROOT = Path(__file__).resolve().parents[1] / "config"
log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Profile:
    model: str
    reasoning_effort: str
    temperature: float

    def completion_args(self):
        args = {}
        # Models whose temperature follows reasoning_effort reject an explicit
        # temperature (API error 3051); omit it when an effort is requested.
        if not (self.reasoning_effort and mistral_settings.temperature_controlled(self.model)):
            args["temperature"] = self.temperature
        if self.reasoning_effort:
            args["reasoning_effort"] = self.reasoning_effort
        return args


def defaults():
    return {level: Profile(model, effort, temperature) for level, model, effort, temperature in (
        (1, "mistral-small-2603", "none", .2),
        (3, "mistral-small-2603", "high", .2),
        (5, "mistral-5-0-nano", "low", .2),
        (7, "mistral-5-0-flash", "high", .2),
        (9, "mistral-large-4-0", "high", .2),
        (11, "mistral-large-4-0", "high", 1.1),
    )}


def valid_level(level):
    if type(level) is not int or level not in LEVELS:
        raise config_store.InvalidConfig("INTELLIGENCE : 1, 3, 5, 7, 9, 11")
    return level


def validate_profiles(data):
    if not isinstance(data, dict) or set(data) != {str(n) for n in LEVELS}:
        raise config_store.InvalidConfig("Les six profils Intelligence sont requis.")
    result = {}
    for level in LEVELS:
        row = data[str(level)]
        if not isinstance(row, dict) or set(row) != {"model", "reasoning_effort", "temperature"}:
            raise config_store.InvalidConfig(f"Profil {level} invalide.")
        model, effort, temperature = row["model"], row["reasoning_effort"], row["temperature"]
        if not model_catalogue.valid_id(model):
            raise config_store.InvalidConfig(f"Profil {level} : identifiant de modèle invalide.")
        if not isinstance(effort, str) or (effort and effort not in mistral_settings.reasoning_options(model)):
            raise config_store.InvalidConfig(f"Profil {level} : raisonnement non pris en charge pour ce modèle.")
        if (type(temperature) not in (int, float) or not 0 <= temperature <= 1.5
                or not math.isfinite(temperature)):
            raise config_store.InvalidConfig(f"Profil {level} : température entre 0 et 1.5 attendue.")
        result[level] = Profile(model, effort, float(temperature))
    return result


class Controller:
    """Adapters call set_level(int); resolve() returns an immutable request snapshot.

    No callbacks run on adapter threads. Only the terminal owner renders UART.
    Profiles and selection have distinct files; admin saves cannot reset the dial.
    """
    def __init__(self, directory=ROOT):
        self.profiles_path = Path(directory) / "intelligence-profiles.json"
        self.state_path = Path(directory) / "intelligence-state.json"

    def profiles(self):
        with config_store.locked(self.profiles_path):
            if not self.profiles_path.exists():
                return defaults()
            try:
                data = json.loads(config_store.read_bytes(self.profiles_path))
                if (not isinstance(data, dict) or type(data.get("version")) is not int
                        or data["version"] != 1):
                    raise ValueError
                return validate_profiles(data.get("profiles"))
            except (ValueError, UnicodeError):
                raise config_store.InvalidConfig("Configuration Intelligence invalide.") from None

    def wheel_enabled(self):
        """Administrative opt-out; default on, independent of profile selection."""
        path = self.profiles_path.with_name("intelligence-wheel.json")
        with config_store.locked(path):
            if not path.exists():
                return True
            try:
                data = json.loads(config_store.read_bytes(path))
                if (not isinstance(data, dict) or data.get("version") != 1
                        or type(data.get("enabled")) is not bool):
                    raise ValueError
                return data["enabled"]
            except (ValueError, UnicodeError):
                raise config_store.InvalidConfig("Configuration molette invalide.") from None

    def set_wheel_enabled(self, enabled):
        if type(enabled) is not bool:
            raise config_store.InvalidConfig("Etat molette invalide.")
        path = self.profiles_path.with_name("intelligence-wheel.json")
        config_store.atomic_write(path, (json.dumps({"version": 1, "enabled": enabled}) + "\n").encode())

    def save_profiles(self, data):
        profiles = validate_profiles(data)
        config_store.atomic_write(self.profiles_path, (json.dumps({"version": 1, "profiles": {
            str(n): asdict(p) for n, p in profiles.items()}}, indent=2) + "\n").encode())

    @property
    def level(self):
        with config_store.locked(self.state_path):
            if not self.state_path.exists():
                return 5
            try:
                data = json.loads(config_store.read_bytes(self.state_path))
                if (not isinstance(data, dict) or type(data.get("version")) is not int
                        or data["version"] != 1):
                    raise ValueError
                return valid_level(data.get("level"))
            except (ValueError, UnicodeError):
                raise config_store.InvalidConfig("Position Intelligence invalide.") from None

    def set_level(self, level):
        valid_level(level)
        config_store.atomic_write(self.state_path, (json.dumps({"version": 1, "level": level}) + "\n").encode())
        return level

    def resolve(self, *, with_level=False):
        level = self.level
        profile = self.profiles()[level]
        return (level, profile) if with_level else profile


controller = Controller()


def snapshot(*, with_level=False):
    """Optionally include the position from the same immutable selection."""
    try:
        return controller.resolve(with_level=with_level)
    except (config_store.InvalidConfig, config_store.StorageFailure, OSError):
        log.warning("intelligence configuration unavailable; using default profile 5")
        return (5, defaults()[5]) if with_level else defaults()[5]


def indicator():
    try:
        return f"I:{controller.level:02d}"
    except (config_store.InvalidConfig, config_store.StorageFailure, OSError):
        return "I:??"


def command(text):
    """None means not a command; otherwise a short local acknowledgement/error."""
    match = re.fullmatch(r"\s*(?:INTELLIGENCE|I)(?:\s+(.*?))?\s*", text or "", re.IGNORECASE)
    if match is None:
        return None
    argument = (match[1] or "").strip()
    try:
        if argument:
            if argument not in {str(n) for n in LEVELS}:
                raise config_store.InvalidConfig("INTELLIGENCE : 1, 3, 5, 7, 9, 11")
            from . import intelligence_hardware
            if intelligence_hardware.active():
                return "INTELLIGENCE : utilisez la molette"
            controller.set_level(int(argument))
        level = controller.level
        return f"INTELLIGENCE : {level:02d} - " + ("ÇA CHAUFFE !" if level == 11 else LABELS[level])
    except config_store.InvalidConfig as error:
        return str(error)
    except (config_store.StorageFailure, OSError):
        return "INTELLIGENCE : sauvegarde impossible"


MAX_PROMPT_CHARS = 16000


def validate_prompt(text):
    if (not isinstance(text, str) or not text.strip() or len(text) > MAX_PROMPT_CHARS
            or any(ord(c) < 32 and c not in '\n\r\t' for c in text)):
        raise config_store.InvalidConfig("Prompt attendu : 1 à 16000 caractères, sans caractères de contrôle.")
    return text


def prompt_overrides(path):
    if not path.exists() and not path.is_symlink():
        return {}
    try:
        data = json.loads(config_store.read_bytes(path))
        if (not isinstance(data, dict) or data.get('version') != 1
                or not isinstance(data.get('prompts'), dict)
                or set(data['prompts']) - {str(n) for n in LEVELS}):
            raise ValueError
        return {key: validate_prompt(value) for key, value in data['prompts'].items()}
    except (ValueError, UnicodeError):
        raise config_store.InvalidConfig("Prompts Intelligence illisibles ; fichier conservé.") from None


def prompt_revision(text):
    import hashlib
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def load_prompt(level):
    valid_level(level)
    path = controller.profiles_path.with_name('intelligence-prompts.json')
    with config_store.locked(path):
        overrides = prompt_overrides(path)
        return overrides.get(str(level)) or config_store.read_bytes(
            ROOT / f'intelligence_{level}_prompt.txt').decode('utf-8')


def save_prompt(level, text, revision, *, restore=False):
    valid_level(level)
    if not restore:
        validate_prompt(text)
    path = controller.profiles_path.with_name('intelligence-prompts.json')
    with config_store.locked(path):
        if revision != prompt_revision(load_prompt(level)):
            raise config_store.InvalidConfig("Prompt modifié dans une autre page ; rechargez avant de réessayer.")
        overrides = prompt_overrides(path)
        if restore:
            overrides.pop(str(level), None)
        else:
            overrides[str(level)] = text
        config_store.atomic_write(path, (json.dumps({'version': 1, 'prompts': overrides},
                                                   ensure_ascii=False, indent=2) + '\n').encode('utf-8'))


def validate_vibe_aliases(data):
    """Blank selects Vibe's own default. Never inherit a chat profile."""
    if not isinstance(data, dict) or set(data) != {str(n) for n in LEVELS} or any(
        not isinstance(v, str) or (v and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", v))
        for v in data.values()
    ):
        raise ValueError("Alias VIBE invalides.")
    return data


def vibe_aliases():
    path = controller.profiles_path.with_name("vibe-models.json")
    if not path.exists():
        return {str(n): "" for n in LEVELS}
    return validate_vibe_aliases(json.loads(config_store.read_bytes(path)))


def save_vibe_aliases(data):
    path = controller.profiles_path.with_name("vibe-models.json")
    config_store.atomic_write(path, (json.dumps(validate_vibe_aliases(data), indent=2) + "\n").encode())
