import os
import sys
import json
import tempfile
from threading import Lock

def get_exe_dir():
    if getattr(sys, 'frozen', False):
        return os.path.dirname(sys.executable)
    else:
        return os.path.dirname(os.path.abspath(__file__))

# 个人收藏存放在程序旁边；读取静态资源时也兼容 PyInstaller 的内部目录。
DATA_DIR = os.path.join(get_exe_dir(), "data")
BUNDLED_DATA_DIR = os.path.join(
    getattr(sys, "_MEIPASS", os.path.join(get_exe_dir(), "_internal")), "data"
) if getattr(sys, "frozen", False) else None
RUNE_SAVE_FILE = os.path.join(DATA_DIR, "saved_runes.json")
ITEM_SAVE_FILE = os.path.join(DATA_DIR, "saved_items.json")
_collection_lock = Lock()

STYLE_MAP = {}  
PERK_MAP = {}   
ITEM_MAP = {}   

def get_data_path(*parts):
    external = os.path.join(DATA_DIR, *parts)
    if BUNDLED_DATA_DIR and not os.path.exists(external):
        bundled = os.path.join(BUNDLED_DATA_DIR, *parts)
        if os.path.exists(bundled):
            return bundled
    return external


def read_local_resource(filename, empty):
    try:
        with open(get_data_path(filename), "r", encoding="utf-8-sig") as handle:
            value = json.load(handle)
        if not isinstance(value, type(empty)):
            raise ValueError("文件的数据格式无效")
        return value
    except FileNotFoundError:
        return empty
    except (OSError, ValueError) as error:
        print(f"[资源] 无法读取 {filename}: {error}")
        return empty


def init_local_resources():
    """初始化读取 data 目录下的本地资源"""
    STYLE_MAP.clear()
    PERK_MAP.clear()
    ITEM_MAP.clear()
    for tree in read_local_resource("runesReforged.json", []):
        try:
            STYLE_MAP[tree["id"]] = {
                "name": tree["name"],
                "icon": get_data_path(tree["icon"]).replace("\\", "/"),
            }
            for slot in tree["slots"]:
                for rune in slot["runes"]:
                    PERK_MAP[rune["id"]] = {
                        "name": rune["name"],
                        "icon": get_data_path(rune["icon"]).replace("\\", "/"),
                    }
        except (KeyError, TypeError) as error:
            print(f"[资源] 跳过无效的符文系: {error}")
                        
    # 2. 补全 9 个属性碎片 
    stat_mods = {
        5008: ("适应之力", "StatModsAdaptiveForceIcon.png"),
        5005: ("攻击速度", "StatModsAttackSpeedIcon.png"),
        5007: ("技能急速", "StatModsCDRScalingIcon.png"),
        5011: ("固定生命值", "StatModsHealthPlusIcon.png"),
        5001: ("成长生命值", "StatModsHealthScalingIcon.png"),
        5010: ("移动速度", "StatModsMovementSpeedIcon.png"),
        5013: ("韧性及抗性", "StatModsTenacityIcon.png"),
        5002: ("护甲(旧)", "StatModsArmorIcon.png"),
        5003: ("魔抗(旧)", "StatModsMagicResIcon.png"),
    }
    for mod_id, (name, icon_name) in stat_mods.items():
        PERK_MAP[mod_id] = {
            "name": name,
            "icon": get_data_path("perk-images", "StatMods", icon_name).replace("\\", "/")
        }

    # 3. 解析装备
    items = read_local_resource("item.json", {}).get("data")
    if not isinstance(items, dict):
        return
    for item_id, info in items.items():
        try:
            icon_path = get_data_path("images", "item", info["image"]["full"])
            if not os.path.isfile(icon_path):
                icon_path = get_data_path("item", info["image"]["full"])
            ITEM_MAP[int(item_id)] = {"name": info["name"], "icon": icon_path.replace("\\", "/")}
        except (KeyError, TypeError, ValueError) as error:
            print(f"[资源] 跳过无效的装备 {item_id}: {error}")

def get_perk(id): return PERK_MAP.get(id, {"name": f"未知({id})", "icon": ""})
def get_style(id): return STYLE_MAP.get(id, {"name": f"未知({id})", "icon": ""})
def get_item(id): return ITEM_MAP.get(id, {"name": f"未知({id})", "icon": ""})

# ================= 收藏管理 =================
def load_json(filepath, *, for_update=False):
    try:
        with open(filepath, "r", encoding="utf-8-sig") as handle:
            data = json.load(handle)
        if not isinstance(data, list):
            raise ValueError("收藏文件应为列表")
        return data
    except FileNotFoundError:
        return []
    except (OSError, ValueError) as error:
        if for_update:
            raise ValueError(f"无法读取收藏文件 {filepath}: {error}") from error
        print(f"[收藏] 无法读取 {filepath}: {error}")
        return []

def save_json(filepath, data):
    directory = os.path.dirname(os.path.abspath(filepath))
    os.makedirs(directory, exist_ok=True)
    temporary_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=directory, delete=False
        ) as handle:
            temporary_path = handle.name
            json.dump(data, handle, ensure_ascii=False, indent=2)
        os.replace(temporary_path, filepath)
    finally:
        if temporary_path and os.path.exists(temporary_path):
            os.unlink(temporary_path)

def get_saved_runes():
    with _collection_lock:
        return load_json(RUNE_SAVE_FILE)


def get_saved_items():
    with _collection_lock:
        return load_json(ITEM_SAVE_FILE)


def save_rune(name, champion, primary, sub, perks):
    with _collection_lock:
        data = load_json(RUNE_SAVE_FILE, for_update=True)
        data.append({"name": name, "champion": champion, "primary": primary, "sub": sub, "perks": perks})
        save_json(RUNE_SAVE_FILE, data)


def _delete_collection_entry(filepath, index):
    with _collection_lock:
        data = load_json(filepath)
        if 0 <= index < len(data):
            data.pop(index)
            save_json(filepath, data)


def delete_rune(index):
    _delete_collection_entry(RUNE_SAVE_FILE, index)


def save_item_set(name, champion, items):
    with _collection_lock:
        data = load_json(ITEM_SAVE_FILE, for_update=True)
        data.append({"name": name, "champion": champion, "items": items})
        save_json(ITEM_SAVE_FILE, data)


def delete_item_set(index):
    _delete_collection_entry(ITEM_SAVE_FILE, index)

# ================= LCU 一键应用符文 =================
async def apply_rune_to_client(connection, name, primary, sub, perks):
    try:
        resp = await connection.request('get', '/lol-perks/v1/pages')
        if not 200 <= resp.status < 300:
            return False, f"读取符文页失败（客户端状态 {resp.status}）"
        pages = await resp.json()
        editable_page = next((p for p in pages if p.get('isEditable')), None)

        rune_data = {"name": name[:15], "primaryStyleId": primary, "subStyleId": sub, "selectedPerkIds": perks, "current": True}
        if editable_page:
            res = await connection.request('put', f'/lol-perks/v1/pages/{editable_page["id"]}', json=rune_data)
        else:
            res = await connection.request('post', '/lol-perks/v1/pages', json=rune_data)
            
        if 200 <= res.status < 300:
            return True, "应用成功！"
        return False, f"客户端拒绝应用符文（状态 {res.status}）"
    except Exception as error:
        return False, str(error)
