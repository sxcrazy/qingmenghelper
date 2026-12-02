import os

import requests

from resource_manager import DATA_DIR, read_local_resource, save_json


CDN_ROOT = "https://ddragon.leagueoflegends.com"


def get_data_dir():
    return DATA_DIR


def _download_map(catalog, filename):
    try:
        response = requests.get(f"{CDN_ROOT}/api/versions.json", timeout=10)
        response.raise_for_status()
        version = response.json()[0]
        response = requests.get(f"{CDN_ROOT}/cdn/{version}/data/zh_CN/{catalog}.json", timeout=10)
        response.raise_for_status()
        mapping = {}
        for info in response.json()["data"].values():
            name = info["name"]
            if catalog == "champion" and info.get("title"):
                name = f'{info["title"]} {name}'
            mapping[str(info["key"])] = name
        if mapping:
            save_json(os.path.join(DATA_DIR, filename), mapping)
        return mapping
    except (requests.RequestException, OSError, AttributeError, IndexError, KeyError, TypeError, ValueError) as error:
        print(f"[资源] 下载 {filename} 失败: {error}")
        return {}


def download_champion_map():
    return _download_map("champion", "champion_cache.json")


def download_spell_map():
    return _download_map("summoner", "spell_cache.json")


def _load_map(filename):
    return {
        key: value for key, value in read_local_resource(filename, {}).items()
        if key.isdecimal() and isinstance(value, str) and value
    }


def load_champion_map():
    return _load_map("champion_cache.json")


def load_spell_map():
    return _load_map("spell_cache.json")


if __name__ == "__main__":
    champions = load_champion_map()
    spells = load_spell_map()
    print(f"英雄数量: {len(champions)}")
    print(f"技能数量: {len(spells)}")
    print("示例英雄:", list(champions.items())[:3])
    print("示例技能:", list(spells.items())[:3])
