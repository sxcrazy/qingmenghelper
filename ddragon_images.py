import os
import tempfile
from time import monotonic

import requests

from resource_manager import DATA_DIR, get_data_path, read_local_resource, save_json


CDN_ROOT = "https://ddragon.leagueoflegends.com"
RETRY_DELAY = 60
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
CHAMPION_KEY_CACHE = "images/champion/keys.json"
SPELL_KEY_CACHE = "images/spell/keys.json"

# 随包提供的技能图标可在首次离线打开时使用。
LOCAL_SPELL_KEYS = {
    "1": "SummonerBoost",
    "3": "SummonerExhaust",
    "4": "SummonerFlash",
    "6": "SummonerHaste",
    "7": "SummonerHeal",
    "11": "SummonerSmite",
    "12": "SummonerTeleport",
    "13": "SummonerMana",
    "14": "SummonerDot",
    "21": "SummonerBarrier",
    "30": "SummonerPoroRecall",
    "31": "SummonerPoroThrow",
    "32": "SummonerSnowball",
    "39": "SummonerSnowURFSnowball_Mark",
    "54": "Summoner_UltBookPlaceholder",
    "55": "Summoner_UltBookSmitePlaceholder",
    "2201": "SummonerCherryHold",
    "2202": "SummonerCherryFlash",
}


def _valid_asset_key(value):
    return isinstance(value, str) and value.isascii() and value.isidentifier()


def _load_asset_keys(filename):
    return {
        key: value for key, value in read_local_resource(filename, {}).items()
        if key.isdecimal() and _valid_asset_key(value)
    }


class ImageHelper:
    def __init__(self):
        local_version = read_local_resource("item.json", {}).get("version")
        self.version = local_version if isinstance(local_version, str) and local_version else "14.7.1"
        self.champion_id_to_eng = _load_asset_keys("champion_eng_keys.json")
        self.champion_id_to_eng.update(_load_asset_keys(CHAMPION_KEY_CACHE))
        self._spell_id_to_eng = {**LOCAL_SPELL_KEYS, **_load_asset_keys(SPELL_KEY_CACHE)}
        self._version_check_after = 0
        self._cdn_retry_after = 0
        self._catalog_retry_after = {}
        self._image_retry_after = {}

    @property
    def base_url(self):
        return f"{CDN_ROOT}/cdn/{self.version}"

    def update_version(self):
        now = monotonic()
        if now < self._version_check_after:
            return
        self._version_check_after = now + RETRY_DELAY
        try:
            response = requests.get(f"{CDN_ROOT}/api/versions.json", timeout=3)
            response.raise_for_status()
            version = response.json()[0]
            if not isinstance(version, str) or not version:
                raise ValueError("版本号格式无效")
            self.version = version
            self._version_check_after = now + 3600
        except (requests.ConnectionError, requests.Timeout) as error:
            self._cdn_retry_after = now + RETRY_DELAY
            print(f"[图标] 图标服务器暂不可用: {error}")
        except (requests.RequestException, IndexError, KeyError, TypeError, ValueError) as error:
            print(f"[图标] 版本更新失败: {error}")

    def _update_catalog(self, catalog, filename, mapping):
        now = monotonic()
        if now < self._cdn_retry_after or now < self._catalog_retry_after.get(catalog, 0):
            return
        self.update_version()
        if monotonic() < self._cdn_retry_after:
            return
        self._catalog_retry_after[catalog] = now + RETRY_DELAY
        try:
            response = requests.get(f"{self.base_url}/data/zh_CN/{catalog}.json", timeout=5)
            response.raise_for_status()
            for asset_key, info in response.json()["data"].items():
                if _valid_asset_key(asset_key):
                    mapping[str(info["key"])] = asset_key
            self._catalog_retry_after[catalog] = now + 3600
            save_json(os.path.join(DATA_DIR, filename), mapping)
        except (requests.ConnectionError, requests.Timeout):
            self._cdn_retry_after = monotonic() + RETRY_DELAY
        except (requests.RequestException, OSError, AttributeError, KeyError, TypeError, ValueError) as error:
            print(f"[图标] 无法更新 {catalog} 图标映射: {error}")

    def _get_icon_path(self, kind, key):
        filename = f"{key}.png"
        for parts in (("images", kind, filename), (kind, filename)):
            path = get_data_path(*parts)
            try:
                if os.path.getsize(path) > len(PNG_SIGNATURE):
                    return path
            except OSError:
                pass

        cache_key = (kind, key)
        now = monotonic()
        if now < self._cdn_retry_after or now < self._image_retry_after.get(cache_key, 0):
            return None

        self.update_version()
        if monotonic() < self._cdn_retry_after:
            return None
        destination = os.path.join(DATA_DIR, "images", kind, filename)
        temp_path = None
        try:
            response = requests.get(f"{self.base_url}/img/{kind}/{filename}", timeout=4)
            response.raise_for_status()
            if not response.content.startswith(PNG_SIGNATURE):
                raise ValueError("图标数据格式无效")
            directory = os.path.dirname(destination)
            os.makedirs(directory, exist_ok=True)
            with tempfile.NamedTemporaryFile(dir=directory, delete=False) as handle:
                temp_path = handle.name
                handle.write(response.content)
            os.replace(temp_path, destination)
            self._image_retry_after.pop(cache_key, None)
            return destination
        except (requests.ConnectionError, requests.Timeout):
            self._cdn_retry_after = monotonic() + RETRY_DELAY
            return None
        except (requests.RequestException, OSError, ValueError):
            self._image_retry_after[cache_key] = monotonic() + RETRY_DELAY
            return None
        finally:
            if temp_path and os.path.exists(temp_path):
                os.unlink(temp_path)

    def get_champion_icon_path(self, champion_id):
        key = str(champion_id)
        if not key.isdecimal() or key == "0":
            return None
        if key not in self.champion_id_to_eng:
            self._update_catalog("champion", CHAMPION_KEY_CACHE, self.champion_id_to_eng)
        name = self.champion_id_to_eng.get(key)
        return self._get_icon_path("champion", name) if name else None

    def get_item_icon_path(self, item_id):
        key = str(item_id)
        if not key.isdecimal() or key == "0":
            return None
        return self._get_icon_path("item", key)

    def get_profile_icon_path(self, icon_id):
        key = str(icon_id)
        return self._get_icon_path("profileicon", key) if key.isdecimal() else None

    def get_spell_icon_path(self, spell_id):
        key = str(spell_id)
        if not key.isdecimal() or key == "0":
            return None
        if key not in self._spell_id_to_eng:
            self._update_catalog("summoner", SPELL_KEY_CACHE, self._spell_id_to_eng)
        name = self._spell_id_to_eng.get(key)
        return self._get_icon_path("spell", name) if name else None


_image_helper = None


def get_image_helper():
    global _image_helper
    if _image_helper is None:
        _image_helper = ImageHelper()
    return _image_helper
