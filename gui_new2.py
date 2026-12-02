import sys
import asyncio
import threading
import queue
import os
from dataclasses import dataclass, field
from html import escape
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlencode, urlsplit
from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QApplication, QMainWindow, QWidget, QVBoxLayout,
    QHBoxLayout, QLabel, QPushButton, QFrame,
    QLineEdit, QCheckBox, QTabWidget, QTextBrowser,
    QComboBox, QCompleter, QMessageBox, QInputDialog, QMenu
)
from PySide6.QtGui import QFont, QIcon, QImage, QKeySequence, QShortcut

# ================= 导入原有逻辑模块 =================
from lcu_driver import Connector
from lol_map import load_champion_map
from ddragon_images import get_image_helper
from player_rating import find_player_participant, participant_players, rate_recent_matches
from resource_manager import (
    init_local_resources, get_perk, get_style,
    get_saved_runes, save_rune, delete_rune, apply_rune_to_client, get_data_path
)

is_monitoring_lock = threading.Lock()
log_queue = queue.Queue()
monitor_stop = threading.Event()

# ---- 紧凑/高级暗色调 ----
COLOR_BG_MAIN = "#1a1b26"       
COLOR_BG_CARD = "#24283b"       
COLOR_TEXT_MAIN = "#c0caf5"     
COLOR_TEXT_SUB = "#7aa2f7"      
COLOR_ACCENT = "#7aa2f7"        
COLOR_SUCCESS = "#9ece6a"       
COLOR_DANGER = "#f7768e"        
COLOR_WARN = "#e0af68"          

# 修复白格子占位符用的 1x1 透明像素 Base64
TRANSPARENT_IMG = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNkYAAAAAYAAjCB0C8AAAAASUVORK5CYII="

def path_to_url(p):
    if not p: return ""
    return p.replace('\\', '/')

def html_text(line):
    safe = line.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    return f'<div style="color:{COLOR_TEXT_MAIN}; text-decoration:none; font-size:14px; font-weight:bold;">{safe}</div>'

champion_map = load_champion_map()
is_monitoring = False
last_my_champion_id = 0 

main_window = None          
monitor_loop = None         
image_helper = None         
active_connection = None
background_jobs = set()

def gui_print(target,*args, **kwargs):
    sep = kwargs.get('sep', ' ')
    end = kwargs.get('end', '\n')
    text = sep.join(str(arg) for arg in args) + end
    log_queue.put((target,text))

def print_monitor(*args,**kwargs): gui_print('monitor',*args,**kwargs)
def print_rune(*args,**kwargs): gui_print('rune',*args,**kwargs)


def player_link(action, name, tag, puuid="", queue_id=None):
    values = {"name": name, "tag": tag, "puuid": puuid}
    if queue_id is not None:
        values["queue"] = queue_id
    return escape(f"action:{action}?{urlencode(values, quote_via=quote)}", quote=True)


def status_message(color, message):
    return f'<div style="color:{color}; font-size:14px; padding:10px;">{escape(message)}</div>'

TIER_TRANSLATE = {
    "IRON": "坚韧黑铁", "BRONZE": "英勇黄铜", "SILVER": "不屈白银",
    "GOLD": "荣耀黄金", "PLATINUM": "华贵铂金", "EMERALD": "流光翡翠",     
    "DIAMOND": "璀璨钻石", "MASTER": "超凡大师", "GRANDMASTER": "傲世宗师",
    "CHALLENGER": "最强王者", "NONE": "未定级"
}

# 像素扫描精准裁切段位图标透明留白
def get_tier_icon_url(tier):
    tier_lower = tier.lower()
    if tier_lower in ["none", "unranked"]: return ""
    
    # 用全新文件名 -trim.png 强制重新生成
    cropped_path = get_data_path("rank", f"emblem-{tier_lower}-trim.png")
    if os.path.exists(cropped_path):
        return path_to_url(cropped_path)
        
    original_path = get_data_path("rank", f"emblem-{tier_lower}.png")
    if not os.path.exists(original_path): return ""
    
    try:
        img = QImage(original_path)
        if img.isNull(): return path_to_url(original_path)
        
        if img.format() != QImage.Format_ARGB32:
            img = img.convertToFormat(QImage.Format_ARGB32)
        
        w, h = img.width(), img.height()
        if w == 0 or h == 0: return path_to_url(original_path)
        
        ALPHA_THRESHOLD = 20
        STEP = max(1, min(w, h) // 120)  # 自适应步长，平衡精度与性能
        
        min_x, min_y = w, h
        max_x, max_y = -1, -1
        
        # 网格扫描，找出真正不透明像素的边界
        for y in range(0, h, STEP):
            for x in range(0, w, STEP):
                if ((img.pixel(x, y) >> 24) & 0xFF) > ALPHA_THRESHOLD:
                    if x < min_x: min_x = x
                    if y < min_y: min_y = y
                    if x > max_x: max_x = x
                    if y > max_y: max_y = y
        
        if max_x <= min_x or max_y <= min_y:
            return path_to_url(original_path)
        
        # 加点边距防止采样误差导致截断
        margin = STEP * 2
        x = max(0, min_x - margin)
        y = max(0, min_y - margin)
        width = min(w - x, max_x - min_x + 1 + margin * 2)
        height = min(h - y, max_y - min_y + 1 + margin * 2)
        
        cropped = img.copy(x, y, width, height)
        return path_to_url(cropped_path if cropped.save(cropped_path, "PNG") else original_path)
    except Exception:
        return path_to_url(original_path)

# === 段位缓存系统 ===
rank_cache = {}

async def get_player_tier(connection, puuid):
    if puuid in rank_cache: return rank_cache[puuid]
    try:
        resp = await connection.request('get', f'/lol-ranked/v1/ranked-stats/{puuid}', timeout=5)
        if resp.status == 200:
            data = await resp.json()
            highest_tier = "NONE"
            for q in data.get('queues', []):
                t = q.get('tier', 'NONE')
                if t not in ['NONE', 'UNRANKED']:
                    highest_tier = t
                    if q.get('queueType') == 'RANKED_SOLO_5x5':
                        break
            rank_cache[puuid] = highest_tier
            return highest_tier
    except Exception as e:
        print(f"[rank] 获取段位失败: {e}")
    return "NONE"

async def update_opgg_data(champion_id, connection):
    global image_helper
    if champion_id == 0 or not connection: return
    cn_name = champion_map.get(str(champion_id), "未知英雄")
    eng_name = image_helper.champion_id_to_eng.get(str(champion_id), "").lower() if image_helper else ""
    
    champ_icon = image_helper.get_champion_icon_path(champion_id) if image_helper else None
    img_html = f'<img src="file:///{path_to_url(champ_icon)}" width="64" height="64" style="border-radius:10px; border:1px solid {COLOR_ACCENT};">' if champ_icon else ''
    
    def get_header():
        opgg_url = f"https://www.op.gg/champions/{eng_name}/build"
        return f"""
        <table width="100%" style="margin-bottom:12px; padding-bottom:12px; border-bottom:1px solid rgba(255,255,255,0.05);"><tr>
            <td width="80" valign="top">{img_html}</td>
            <td valign="top">
                <span style="color:{COLOR_TEXT_MAIN}; font-size:22px; font-weight:bold;">{cn_name}</span> 
                <span style="color:{COLOR_WARN}; font-size:13px; font-weight:bold; margin-left:10px; background:rgba(224, 175, 104, 0.15); padding:4px 8px; border-radius:4px;">🛡️ 绝活符文夹</span><br>
                <div style="margin-top: 12px;">
                    <a href="{opgg_url}" style="color:{COLOR_ACCENT}; text-decoration:none; font-size:13px; font-weight:bold; background:rgba(122,162,247,0.15); padding:8px 14px; border-radius:4px; margin-right:10px;">🌍 网页查 OP.GG</a>
                    <a href="action:import_rune:{cn_name}" style="color:{COLOR_SUCCESS}; text-decoration:none; font-size:13px; font-weight:bold; background:rgba(158,206,106,0.15); padding:8px 14px; border-radius:4px;">⬇️ 抓取当前符文</a>
                </div>
            </td>
        </tr></table>
        """
    
    print_rune("CLEAR")
    print_rune(get_header())

    saved_runes = get_saved_runes()
    my_runes = [(idx, rune) for idx, rune in enumerate(saved_runes) if rune['champion'] in [cn_name, '通用']]
    if my_runes:
        for real_idx, r in my_runes:
            p_style, s_style = get_style(r['primary']), get_style(r['sub'])
            icons = "".join([f'<img src="file:///{get_perk(pid)["icon"]}" width="36" height="36" style="margin-right:4px; border-radius:4px;">' for pid in r['perks'] if get_perk(pid)['icon']])
            print_rune(f"""
            <table width="100%" cellpadding="10" cellspacing="0" style="background:{COLOR_BG_CARD}; border:1px solid rgba(255,255,255,0.03); border-left: 4px solid {COLOR_SUCCESS}; border-radius:6px; margin-bottom:10px;"><tr>
                <td width="55" valign="middle"><img src="file:///{p_style['icon']}" width="42" height="42" style="border-radius:21px;"><br><img src="file:///{s_style['icon']}" width="22" height="22" style="margin-top:4px; border-radius:11px; margin-left:10px;"></td>
                <td valign="middle"><b style="color:{COLOR_TEXT_MAIN}; font-size:15px;">{escape(r['name'])}</b><br><div style="margin-top:8px;">{icons}</div></td>
                <td width="100" align="right" valign="middle">
                    <a href="action:apply_rune:{real_idx}" style="display:inline-block; background:rgba(158,206,106,0.2); color:{COLOR_SUCCESS}; padding:8px 14px; border-radius:4px; text-decoration:none; font-weight:bold; font-size:13px; margin-bottom:8px;">🚀 应用</a><br>
                    <a href="action:delete_rune:{real_idx}" style="color:{COLOR_DANGER}; text-decoration:none; font-size:13px; font-weight:bold;">🗑️ 删除</a>
                </td>
            </tr></table>
            """)
    else: print_rune(f"<p style='color:rgba(255,255,255,0.3); padding: 25px; text-align: center; font-size:14px; background:{COLOR_BG_CARD}; border-radius:6px;'>未保存过 <b>{cn_name}</b> 的专属符文</p>")

async def get_player_rank(connection, puuid):
    try:
        endpoint = f'/lol-ranked/v1/ranked-stats/{puuid}'
        resp = await connection.request('get', endpoint, timeout=5)
        if resp.status != 200: return ""
        data = await resp.json()
        
        queue_data = {}
        for q in data.get('queues', []):
            qt = q.get('queueType', '')
            tier = q.get('tier', 'NONE')
            division = q.get('division', '')
            lp = q.get('leaguePoints', 0)
            wins = q.get('wins', 0)
            losses = q.get('losses', 0)
            total = wins + losses
            win_rate = (wins / total * 100) if total > 0 else 0
            cn_tier = TIER_TRANSLATE.get(tier, tier)
            tier_url = get_tier_icon_url(tier)
            if tier in ["MASTER", "GRANDMASTER", "CHALLENGER"]:
                tier_str = f"{cn_tier}"
            elif tier == "NONE":
                tier_str = "未定级"
            else:
                tier_str = f"{cn_tier} {division}"
            queue_data[qt] = {
                "tier_str": tier_str, "lp": lp, "wins": wins,
                "losses": losses, "win_rate": win_rate, "tier_url": tier_url, "tier": tier,
            }
        
        solo = queue_data.get('RANKED_SOLO_5x5', {"tier_str": "未定级", "lp": 0, "wins": 0, "losses": 0, "win_rate": 0, "tier_url": "", "tier": "NONE"})
        flex = queue_data.get('RANKED_FLEX_SR', {"tier_str": "未定级", "lp": 0, "wins": 0, "losses": 0, "win_rate": 0, "tier_url": "", "tier": "NONE"})
        
        # 优化点：剔除进度条，采用 OP.GG 式的干净排版，放大图标，文字两端对齐
        def _rank_card(q, label, accent):
            if not (q["wins"] or q["losses"] or q["tier_url"] or q["lp"]):
                return (f'<td width="49%" style="padding:10px 14px; vertical-align:top;">'
                        f'<b style="color:{COLOR_TEXT_SUB};">{label}</b><br>'
                        f'<span style="color:#a6adc8;">暂无排位数据</span></td>')
            tier_img = f'<img src="file:///{q["tier_url"]}" width="58" height="46">' if q["tier_url"] else ""
            bar_color = accent
            if q["win_rate"] >= 55: bar_color = COLOR_SUCCESS
            elif q["win_rate"] < 45 and q["wins"] + q["losses"] > 0: bar_color = COLOR_DANGER
            
            return (f'<td width="49%" style="padding:16px 20px; vertical-align:top;">'
                    f'<div style="color:rgba(255,255,255,0.5); font-size:13px; font-weight:bold; margin-bottom:14px;">{label}</div>'
                    f'<table width="100%" cellpadding="0" cellspacing="0" style="border:none;"><tr>'
                    f'<td width="72" style="vertical-align:middle;">{tier_img}</td>'
                    f'<td style="vertical-align:middle;">'
                    f'<div style="font-size:18px; font-weight:bold; color:{COLOR_TEXT_MAIN}; letter-spacing: 0.5px;">{q["tier_str"]}</div>'
                    f'<div style="font-size:14px; color:{accent}; font-weight:bold; margin-top:4px;">{q["lp"]} LP</div>'
                    f'</td>'
                    f'<td align="right" style="vertical-align:middle;">'
                    f'<div style="font-size:13px; color:rgba(255,255,255,0.4);">'
                    f'<span style="color:{COLOR_TEXT_MAIN};">{q["wins"]}胜</span> {q["losses"]}负'
                    f'</div>'
                    f'<div style="font-size:13px; color:{bar_color}; font-weight:bold; margin-top:4px;">胜率 {q["win_rate"]:.1f}%</div>'
                    f'</td></tr></table></td>')
        
        rank_html = (f'<table width="100%" cellpadding="0" cellspacing="0" style="border:none;"><tr>'
                     f'{_rank_card(solo, "单排 / 双排", COLOR_ACCENT)}'
                     f'<td width="2" style="background:rgba(255,255,255,0.05);"></td>'
                     f'{_rank_card(flex, "灵活排位", COLOR_SUCCESS)}'
                     f'</tr></table>')
        
        return rank_html
    except Exception as e:
        print(f"[rank] 段位数据异常: {e}")
        return ""

async def resolve_player(connection, name, tag):
    reply = await connection.request(
        "post", "/lol-summoner/v1/summoners/aliases",
        json=[{"gameName": name, "tagLine": tag}], timeout=5,
    )
    if reply.status == 404:
        return ""
    if reply.status != 200:
        raise RuntimeError(f"玩家查询接口状态码 {reply.status}")
    aliases = await reply.json()
    return aliases[0].get("puuid", "") if aliases else ""

QUEUE_NAMES = {440:"灵活排位", 420:"单排/双排", 450:"极地大乱斗", 480:"快速模式", 2400:"海克斯大乱斗", 430:"匹配模式", 3140:"训练营", 1700:"斗魂竞技场"}

def format_k(num):
    return f"{num/1000:.1f}k" if num >= 1000 else str(num)

def _match_image(path, size, height=None):
    if not path:
        return ""
    url = escape(f"file:///{path_to_url(path)}", quote=True)
    return f'<img src="{url}" width="{size}" height="{height or size}">'


def _match_build_icons(participant, stats, item_size):
    items = []
    for index in range(7):
        item_id = stats.get(f"item{index}")
        path = image_helper.get_item_icon_path(item_id) if image_helper and item_id else None
        empty_slot = f'<img src="{TRANSPARENT_IMG}" width="{item_size}" height="{item_size}">'
        items.append(_match_image(path, item_size) or empty_slot)

    perk = get_perk(stats.get("perk0")).get("icon", "")
    style = get_style(stats.get("perkSubStyle")).get("icon", "")
    build_icons = [_match_image(perk, 18), _match_image(style, 15)]
    for key in ("spell1Id", "spell2Id"):
        spell_id = participant.get(key)
        if image_helper and spell_id:
            build_icons.append(_match_image(image_helper.get_spell_icon_path(spell_id), 16))
    return "&#8239;".join(items), " ".join(icon for icon in build_icons if icon)


def _match_kda(stats, separator="&#8239;/&#8239;"):
    kills = stats.get("kills", 0) or 0
    deaths = stats.get("deaths", 0) or 0
    assists = stats.get("assists", 0) or 0
    return f'{kills}{separator}<span style="color:{COLOR_DANGER};">{deaths}</span>{separator}{assists}'


def _render_one_match(match, participant, detail_html="", expandable=True):
    stats = participant.get("stats") or {}
    champion_id = participant.get("championId")
    champ_path = image_helper.get_champion_icon_path(champion_id) if image_helper else None
    champ_icon = _match_image(champ_path, 42)
    champ_name = escape(champion_map.get(str(champion_id), "未知英雄"))
    items, build_icons = _match_build_icons(participant, stats, 18)

    result = stats.get("win")
    if result is True:
        result_text, result_color = "胜利", COLOR_SUCCESS
    elif result is False:
        result_text, result_color = "失败", COLOR_DANGER
    else:
        result_text, result_color = "结果未知", COLOR_TEXT_SUB

    game_id = match.get("gameId")
    queue_name = QUEUE_NAMES.get(match.get("queueId"), "未知模式")
    duration = match.get("gameDuration")
    if isinstance(duration, (int, float)) and 60 <= duration < 24 * 60 * 60:
        queue_name += f" · {int(duration // 60)} 分钟"
    gold = format_k(stats.get("goldEarned") or 0)
    cs = (stats.get("totalMinionsKilled") or 0) + (stats.get("neutralMinionsKilled") or 0)
    action = ""
    if expandable and game_id:
        href = f"action:toggle_match/{game_id}"
        label = "收起对局详情" if detail_html else "展开对局详情"
        action = (f'<br><a href="{href}" style="font-size:13px; font-weight:bold; '
                  f'color:{COLOR_ACCENT};">{label}</a>')
        if champ_icon:
            champ_icon = f'<a href="{href}" title="{label}">{champ_icon}</a>'

    build_row = f"<br>{build_icons}" if build_icons else ""
    row = f"""
        <table width="100%" cellpadding="7" cellspacing="0" bgcolor="{COLOR_BG_CARD}" style="margin-bottom:5px;">
            <tr>
                <td width="44" align="center">{champ_icon}</td>
                <td width="33%">
                    <b style="color:{result_color}; font-size:14px;">{result_text}</b>
                    <b style="color:{COLOR_TEXT_MAIN};">{champ_name}</b><br>
                    <span style="color:#a6adc8; font-size:12px;">{queue_name}</span>{action}
                </td>
                <td width="25%">
                    <b style="color:#a6adc8; font-size:11px;">KDA</b>
                    <b style="color:{COLOR_TEXT_MAIN}; font-size:14px;">{_match_kda(stats)}</b><br>
                    <span style="color:#a6adc8; font-size:11px;">金币 {gold} · 补兵 {cs}</span>
                </td>
                <td align="right">{items}{build_row}</td>
            </tr>
        </table>
    """
    return row + detail_html


def _build_detail_html(match_data, highlight_puuid=""):
    teams = {}
    for participant, player in participant_players(match_data):
        teams.setdefault(participant.get("teamId"), []).append((participant, player))
    if not teams:
        return status_message(COLOR_TEXT_SUB, "这场对局暂无阵容数据。")

    # 两支队伍用各自的行背景，当前查询的玩家单独高亮。
    html_parts = []
    for team_id in sorted(teams, key=str):
        team = teams[team_id]
        if team_id == 100:
            label, color, background = "蓝方队伍", COLOR_ACCENT, "#243452"
        elif team_id == 200:
            label, color, background = "红方队伍", COLOR_DANGER, "#422b40"
        else:
            label = f"队伍 {escape(str(team_id))}" if team_id else "对局阵容"
            color, background = COLOR_TEXT_SUB, COLOR_BG_CARD
        header = (
            f'<tr><th colspan="5" align="left" bgcolor="{background}">'
            f'<span style="color:{color}; font-size:15px;">{label}</span></th></tr>'
            '<tr bgcolor="#202334" style="color:#a6adc8; font-size:11px;">'
            '<th colspan="2" align="left">玩家 / 段位</th>'
            '<th align="center">KDA</th>'
            '<th align="left">装备 / 符文 / 技能</th>'
            '<th align="left">对局数据</th></tr>'
        )

        rows = []
        for index, (participant, player) in enumerate(team):
            stats = participant.get("stats") or {}
            champion_id = participant.get("championId")
            champ_name = escape(champion_map.get(str(champion_id), "未知英雄"))
            champ_path = image_helper.get_champion_icon_path(champion_id) if image_helper else None
            champ_icon = _match_image(champ_path, 32) or '<span style="color:#a6adc8;">—</span>'

            name = player.get("gameName") or player.get("summonerName") or "未知玩家"
            tag = player.get("tagLine") or ""
            puuid = player.get("puuid") or ""
            is_current = bool(highlight_puuid and highlight_puuid == puuid)
            name_color = COLOR_WARN if is_current else COLOR_TEXT_MAIN
            display_name = escape(f"{name}#{tag}" if tag else name)
            if tag:
                display_name = (f'<a href="{player_link("copy", name, tag)}" '
                                f'style="color:{name_color};" title="复制 Riot ID">{display_name}</a>')
            player_link_html = ""
            if puuid:
                player_link_html = (f' · <a href="{player_link("player", name, tag, puuid)}" '
                                    f'style="color:{COLOR_ACCENT};">查看战绩</a>')

            tier = rank_cache.get(puuid, "NONE")
            tier_name = escape(TIER_TRANSLATE.get(tier, tier))
            tier_icon = _match_image(get_tier_icon_url(tier), 20, 16)
            items, build_icons = _match_build_icons(participant, stats, 17)
            build_row = f"<br>{build_icons}" if build_icons else ""
            gold = format_k(stats.get("goldEarned") or 0)
            damage = format_k(stats.get("totalDamageDealtToChampions") or 0)
            cs = (stats.get("totalMinionsKilled") or 0) + (stats.get("neutralMinionsKilled") or 0)
            row_background = "#343344" if is_current else ("#202334" if index % 2 else COLOR_BG_CARD)
            rows.append(f"""
                <tr bgcolor="{row_background}">
                    <td width="34" align="center">{champ_icon}</td>
                    <td width="33%"><b style="color:{name_color};">{display_name}</b><br>
                       <span style="color:#a6adc8; font-size:11px;">{champ_name} · {tier_icon} {tier_name}{player_link_html}</span></td>
                    <td width="15%" align="center"><b style="color:{COLOR_TEXT_MAIN}; font-size:12px;">{_match_kda(stats, "/")}</b></td>
                    <td>{items}{build_row}</td>
                    <td width="70"><span style="color:#a6adc8; font-size:11px;">
                        金币 {gold}<br>伤害 {damage}<br>补兵 {cs}</span></td>
                </tr>
            """)
        html_parts.append(
            f'<table width="100%" cellpadding="5" cellspacing="0" style="margin-bottom:8px;">'
            f'{header}{"".join(rows)}</table>'
        )
    return "".join(html_parts)

async def _fetch_match_detail_data(connection, game_id):
    try:
        resp = await connection.request('get', f'/lol-match-history/v1/games/{game_id}', timeout=6)
        return await resp.json() if resp.status == 200 else None
    except Exception: return None

async def fetch_match_history(connection, puuid):
    response = await connection.request(
        "get", f"/lol-match-history/v1/products/lol/{puuid}/matches", timeout=6
    )
    if response.status != 200:
        raise RuntimeError(f"战绩接口状态码 {response.status}")
    data = await response.json()
    return (data.get("games") or {}).get("games") or []


@dataclass
class MatchRow:
    match: dict
    participant: dict
    summary_html: str
    detail_html: str = ""
    expanded: bool = False
    loading: bool = False
    error: str = ""


@dataclass(eq=False)
class HistoryPage:
    name: str
    tag: str
    puuid: str = ""
    queue_id: str | None = None
    header_html: str = ""
    rating_html: str = ""
    rank_html: str = ""
    rows: dict = field(default_factory=dict)
    error: str = ""
    loading: bool = False
    scroll: int = 0

    @property
    def display_name(self):
        return f"{self.name}#{self.tag}" if self.tag else self.name


def build_match_rows(matches, puuid):
    rows = {}
    for match in matches[:10]:
        participant = find_player_participant(match, puuid)
        if participant and isinstance(participant.get("stats"), dict):
            raw_id = str(match.get("gameId") or "")
            game_id = int(raw_id) if raw_id.isdecimal() else -(len(rows) + 1)
            if game_id not in rows:
                summary = _render_one_match(match, participant, expandable=game_id > 0)
                rows[game_id] = MatchRow(match, participant, summary)
    return rows


def rating_html(rating, detailed=False):
    if rating is None:
        return '<span style="color:#a6adc8;">暂时无法获取战绩</span>'
    label = escape(rating["sample_label"])
    score = rating["score"]
    number = f" · {score:.0f}/100" if score is not None else ""
    summary = (
        f'<b style="color:{rating["color"]};">{escape(rating["tag"])}{number}</b>'
        f' <span style="color:#a6adc8;">{label}</span>'
    )
    win_rate = rating["win_rate"]
    kda = rating["kda"]
    metrics = []
    if win_rate is not None:
        metrics.append(f"胜率 {win_rate:.0f}%")
    if kda is not None:
        metrics.append(f"KDA {kda:.2f}")
    if metrics:
        summary += f' <span style="color:{COLOR_TEXT_MAIN};">{" · ".join(metrics)}</span>'
    if detailed:
        breakdown = ""
        for row in rating["details"]:
            measure = f'{row["score"]:.0f} 分 · 权重 {row["weight"]:g}%' if row["score"] is not None else "未计分"
            breakdown += (
                f'<p style="margin:5px 0;"><b>{escape(row["label"])} {measure}</b>'
                f' <span style="color:#a6adc8;">{escape(row["text"])}</span></p>'
            )
        return (
            f'<table width="100%" cellpadding="10" style="background:{COLOR_BG_CARD};"><tr><td>'
            f'<h3 style="margin:0; color:{COLOR_TEXT_MAIN};">近期表现</h3><p>{summary}</p>'
            f'{breakdown}</td></tr></table>'
        )
    parts = " · ".join(f'{row["label"]} {row["score"]:.0f}' for row in rating["details"] if row["score"] is not None)
    if parts:
        summary += f'<br><span style="color:#a6adc8; font-size:11px;">{escape(parts)}</span>'
    return summary


async def load_search_page(connection, page):
    puuid = page.puuid
    ranks = rating = error = ""
    rows = {}
    try:
        if not puuid:
            puuid = await resolve_player(connection, page.name, page.tag)
        if puuid:
            ranks, matches = await asyncio.gather(
                get_player_rank(connection, puuid), fetch_match_history(connection, puuid),
                return_exceptions=True,
            )
            if isinstance(matches, Exception):
                raise matches
            rows = build_match_rows(matches, puuid)
            rating = rating_html(rate_recent_matches(matches, puuid, page.queue_id), detailed=True)
        else:
            error = f"找不到玩家 {page.display_name}。请检查名字和编号。"
    except Exception as exc:
        print(f"[search] 战绩加载失败: {exc}")
        error = "战绩加载失败，请检查客户端连接后重试。"
    main_window.search_page_ready.emit(connection, page, (puuid, ranks if isinstance(ranks, str) else "", rating, rows, error))


async def fetch_my_recent_matches(connection, puuid, name, tag, profile_html):
    page = HistoryPage(name, tag, puuid, header_html=profile_html)
    try:
        matches = await fetch_match_history(connection, puuid)
        page.rows = build_match_rows(matches, puuid)
    except Exception as exc:
        print(f"[home] 主页战绩加载失败: {exc}")
        page.error = "暂时无法读取近期战绩。"
    main_window.home_page_ready.emit(connection, page)


async def load_match_detail(connection, page, game_id, row):
    detail = ""
    try:
        data = await _fetch_match_detail_data(connection, game_id)
        if data:
            player_ids = {player["puuid"] for _, player in participant_players(data) if player.get("puuid")}
            await asyncio.gather(*(get_player_tier(connection, puuid) for puuid in player_ids))
            scoreboards = _build_detail_html(data, highlight_puuid=page.puuid)
            detail = _render_one_match(row.match, row.participant, scoreboards)
    except Exception as exc:
        print(f"[match] 详情加载失败: {exc}")
    main_window.match_detail_ready.emit(connection, page, game_id, detail)


async def fetch_player_rating(connection, puuid, queue_id):
    tier, matches = await asyncio.gather(
        get_player_tier(connection, puuid),
        fetch_match_history(connection, puuid),
        return_exceptions=True,
    )
    rating = None
    if isinstance(matches, Exception):
        print(f"[rating] 战绩获取失败: {matches}")
    else:
        rating = rate_recent_matches(matches, puuid, queue_id)
    return tier if isinstance(tier, str) else "NONE", rating


def render_team_table(team, team_label, ratings, border_color, bg_tint, queue_id=None):
    rows = ""
    for member in team:
        champ_id = member.get('championId', 0)
        puuid = member.get('puuid', '')
        name = member.get('gameName', member.get('summonerName', '?'))
        tagline = member.get('tagLine', '')
        full_name = escape(f"{name}#{tagline}" if tagline else name)
        
        champ_icon = path_to_url(image_helper.get_champion_icon_path(champ_id)) if image_helper and champ_id else ""
        champ_img = (f'<img src="file:///{champ_icon}" width="40" height="40" style="vertical-align:middle;">'
                     if champ_icon else '<span style="color:#a6adc8;">—</span>')
        champ_name = champion_map.get(str(champ_id), "?") if champ_id != 0 else "未选"
        
        spell1_id = member.get('spell1Id', 0)
        spell2_id = member.get('spell2Id', 0)
        spell1_icon = path_to_url(image_helper.get_spell_icon_path(spell1_id)) if image_helper and spell1_id else ""
        spell2_icon = path_to_url(image_helper.get_spell_icon_path(spell2_id)) if image_helper and spell2_id else ""
        spells_html = ""
        if spell1_icon: spells_html += f'<img src="file:///{spell1_icon}" width="24" height="24" style="vertical-align:middle; border-radius:4px; margin-right:4px;">'
        if spell2_icon: spells_html += f'<img src="file:///{spell2_icon}" width="24" height="24" style="vertical-align:middle; border-radius:4px;">'
        
        tier, rating = ratings.get(puuid, ("NONE", None))
        if not puuid:
            rating_cell = '<span style="color:#a6adc8;">身份暂不可用</span>'
        elif puuid not in ratings:
            rating_cell = '<span style="color:#a6adc8;">读取战绩中…</span>'
        else:
            rating_cell = rating_html(rating)
            
        tier_cn = TIER_TRANSLATE.get(tier, tier)
        tier_url = get_tier_icon_url(tier)
        if tier_url:
            tier_img = f'<img src="file:///{tier_url}" width="40" height="32" style="vertical-align:middle; margin-right:8px;" title="{tier_cn}">'
        else:
            tier_img = f'<span style="display:inline-block; width:40px; height:32px; vertical-align:middle; margin-right:8px; background:rgba(255,255,255,0.05); border-radius:4px; text-align:center; line-height:32px; font-size:10px; color:rgba(255,255,255,0.3);">?</span>'        
        name_display = (f'<a href="{player_link("copy", name, tagline)}" style="color:{COLOR_WARN};" title="复制 Riot ID">{full_name}</a>'
                        if tagline else f'<span style="color:{COLOR_TEXT_MAIN}; font-weight:bold;">{full_name}</span>')
        search_link = (f' <a href="{player_link("player", name, tagline, puuid, queue_id)}" style="color:{COLOR_ACCENT};" title="查看战绩和评分依据">战绩</a>'
                       if puuid else '')
        
        rows += (f'<tr>'
                f'<td style="padding:10px 8px; width:52px; text-align:center;">{champ_img}</td>'
                f'<td style="padding:10px 8px; white-space:nowrap;">{tier_img}{name_display}{search_link}</td>'
                f'<td style="padding:10px 8px; color:{COLOR_TEXT_SUB}; font-size:14px; font-weight:bold;">{champ_name}</td>'
                f'<td style="padding:10px 8px; white-space:nowrap;">{spells_html}</td>'
                f'<td style="padding:10px 8px;">{rating_cell}</td>'
                f'</tr>')

    if not rows:
        rows = '<tr><td colspan="5" style="padding:12px; color:#a6adc8;">客户端暂未提供该方阵容。</td></tr>'
    
    header = (f'<tr style="background:{bg_tint};">'
              f'<th colspan="5" style="padding:10px 14px; text-align:left; color:{border_color}; font-size:15px; font-weight:bold; border-radius:6px 6px 0 0;">■ {team_label}</th>'
              f'</tr>')
    
    return (f'<table width="100%" cellpadding="0" cellspacing="0" style="margin-bottom:14px; border:1px solid rgba(255,255,255,0.05); border-radius:6px; font-size:14px; background:{COLOR_BG_CARD};">'
            f'{header}{rows}</table>')

def get_lineup_fingerprint(team):
    keys = ("cellId", "puuid", "championId", "spell1Id", "spell2Id",
            "gameName", "summonerName", "tagLine")
    return tuple(tuple(member.get(key) for key in keys) for member in team)


async def run_champ_select_actions(connection, session, completed, warned):
    _, pick, ban = main_window.monitor_controls
    name_to_id = {name: int(champion_id) for champion_id, name in champion_map.items()}
    wanted = {"pick": pick, "ban": ban}
    for name in (pick, ban):
        if name and name not in name_to_id and name not in warned:
            warned.add(name)
            print_monitor(status_message(COLOR_WARN, f"未找到英雄 {name}，请检查名称。"))
    cell_id = session.get("localPlayerCellId")
    if cell_id is None:
        return
    for row in session.get("actions", []):
        for action in row:
            action_id = action.get("id")
            name = wanted.get(action.get("type"), "")
            champion_id = name_to_id.get(name)
            if (
                action.get("actorCellId") != cell_id
                or not action.get("isInProgress")
                or action.get("completed")
                or action_id is None
                or action_id in completed
                or not champion_id
            ):
                continue
            route = f"/lol-champ-select/v1/session/actions/{action_id}"
            patch = await connection.request("patch", route, json={"championId": champion_id}, timeout=3)
            if not 200 <= patch.status < 300:
                continue
            result = await connection.request("post", f"{route}/complete", timeout=3)
            if 200 <= result.status < 300:
                completed.add(action_id)
                verb = "秒选" if action["type"] == "pick" else "秒禁"
                print_monitor(status_message(COLOR_SUCCESS, f"已{verb} {name}"))


async def monitor_game_flow(connection, user_puuid):
    global last_my_champion_id
    playing = {"GameStart", "InProgress", "Reconnect"}
    completed_actions = set()
    warned_names = set()
    tasks = {}
    fingerprint = None
    previous_phase = None
    selected_team = set()
    failures = 0
    rating_queue = None
    try:
        while not monitor_stop.is_set():
            try:
                response = await connection.request("get", "/lol-gameflow/v1/session", timeout=3)
                if response.status == 404:
                    flow = {}
                elif response.status == 200:
                    flow = await response.json()
                else:
                    raise RuntimeError(f"对局状态接口返回 {response.status}")
            except Exception as e:
                failures += 1
                if failures >= 3:
                    print(f"[monitor] 客户端连接中断: {e}")
                    return
                await asyncio.sleep(1)
                continue

            failures = 0
            phase = flow.get("phase", "None")
            game_data = flow.get("gameData") or {}
            queue_id = (game_data.get("queue") or {}).get("id")
            if queue_id is None:
                queue_id = rating_queue

            if phase not in playing and phase != "ChampSelect":
                for task in tasks.values():
                    task.cancel()
                tasks.clear()
                rating_queue = None
                fingerprint = None
                selected_team.clear()
                completed_actions.clear()
                warned_names.clear()
                if last_my_champion_id:
                    last_my_champion_id = 0
                    print_rune("CLEAR")
            if phase != previous_phase:
                if phase == "ChampSelect":
                    main_window.switch_to_monitor_tab.emit()
                elif phase not in playing:
                    print_monitor("CLEAR_TEAM")
                    print_monitor(status_message(COLOR_TEXT_SUB, "等待对局开始。"))
                previous_phase = phase

            try:
                if phase == "ReadyCheck" and main_window.monitor_controls[0]:
                    check = await connection.request("get", "/lol-matchmaking/v1/ready-check", timeout=3)
                    if check.status == 200:
                        ready = await check.json()
                        if ready.get("state") == "InProgress" and ready.get("playerResponse") == "None":
                            result = await connection.request(
                                "post", "/lol-matchmaking/v1/ready-check/accept", timeout=3
                            )
                            if 200 <= result.status < 300:
                                print_monitor(status_message(COLOR_SUCCESS, "已自动接受匹配。"))
                elif phase == "ChampSelect" or phase in playing:
                    if phase == "ChampSelect":
                        response = await connection.request("get", "/lol-champ-select/v1/session", timeout=3)
                        if response.status != 200:
                            await asyncio.sleep(0.5)
                            continue
                        session = await response.json()
                        my_team = session.get("myTeam", [])
                        their_team = session.get("theirTeam", [])
                        selected_team = {member.get("puuid") for member in my_team if member.get("puuid")}
                        await run_champ_select_actions(connection, session, completed_actions, warned_names)
                        local_cell = session.get("localPlayerCellId")
                        local_champion = next(
                            (member.get("championId", 0) for member in my_team
                             if local_cell is not None and member.get("cellId") == local_cell),
                            0,
                        )
                        if local_champion and local_champion != last_my_champion_id:
                            last_my_champion_id = local_champion
                            await update_opgg_data(local_champion, connection)
                    else:
                        first = game_data.get("teamOne", [])
                        second = game_data.get("teamTwo", [])
                        allies = selected_team | ({user_puuid} if user_puuid else set())
                        if any(member.get("puuid") in allies for member in first):
                            my_team, their_team = first, second
                        elif any(member.get("puuid") in allies for member in second):
                            my_team, their_team = second, first
                        else:
                            my_team, their_team = [], []
                    if queue_id != rating_queue:
                        for task in tasks.values():
                            task.cancel()
                        tasks.clear()
                        rating_queue = queue_id
                    player_ids = {
                        member.get("puuid") for member in my_team + their_team if member.get("puuid")
                    }
                    for puuid in player_ids - tasks.keys():
                        tasks[puuid] = asyncio.create_task(fetch_player_rating(connection, puuid, queue_id))
                    ratings = {}
                    for puuid in player_ids:
                        task = tasks[puuid]
                        if task.done() and not task.cancelled():
                            try:
                                ratings[puuid] = task.result()
                            except Exception as e:
                                print(f"[rating] 评分计算失败: {e}")
                                ratings[puuid] = ("NONE", None)
                    current = (
                        phase, queue_id, get_lineup_fingerprint(my_team),
                        get_lineup_fingerprint(their_team), frozenset(ratings),
                    )
                    if current != fingerprint:
                        print_monitor("CLEAR_TEAM")
                        print_monitor(render_team_table(my_team, "我方阵容", ratings, COLOR_SUCCESS, "#283925", queue_id))
                        print_monitor(render_team_table(their_team, "敌方阵容", ratings, COLOR_DANGER, "#421f31", queue_id))
                        fingerprint = current
            except Exception as e:
                print(f"[monitor] 对局信息更新失败: {e}")
            await asyncio.sleep(0.5 if phase == "ChampSelect" else 1)
    finally:
        for task in tasks.values():
            task.cancel()
        await asyncio.gather(*tasks.values(), return_exceptions=True)


async def disconnect(connection):
    global is_monitoring, active_connection, monitor_loop, last_my_champion_id
    with is_monitoring_lock:
        if active_connection is not connection:
            return
        is_monitoring = False
        active_connection = None
        monitor_loop = None
    last_my_champion_id = 0
    if main_window:
        main_window.loop_ready.emit()
    jobs = tuple(background_jobs)
    for job in jobs:
        job.cancel()
    await asyncio.gather(*jobs, return_exceptions=True)
    print_monitor("CLEAR_TEAM")
    print_monitor(status_message(COLOR_WARN, "与客户端断开，正在等待重连。"))
    print_rune("CLEAR")


async def connect(connection):
    global is_monitoring, monitor_loop, image_helper, active_connection
    try:
        loop = asyncio.get_running_loop()
        if image_helper is None:
            image_helper = await loop.run_in_executor(None, get_image_helper)
            await loop.run_in_executor(None, init_local_resources)
        rank_cache.clear()
        with is_monitoring_lock:
            active_connection = connection
            monitor_loop = loop
            is_monitoring = True
        main_window.loop_ready.emit()
        user_puuid = ""
        history_task = None
        for _ in range(3):
            try:
                response = await connection.request("get", "/lol-summoner/v1/current-summoner", timeout=4)
                if response.status == 200:
                    profile = await response.json()
                    user_puuid = profile.get("puuid", "")
                    name = profile.get("gameName") or "召唤师"
                    tag = profile.get("tagLine") or ""
                    level = profile.get("summonerLevel", 0)
                    xpnow = profile.get("xpSinceLastLevel", 0)
                    xpnext = profile.get("xpUntilNextLevel", 0)
                    icon_path = await loop.run_in_executor(None, image_helper.get_profile_icon_path, profile.get("profileIconId", 29))
                    avatar = f'<img src="file:///{path_to_url(icon_path)}" width="56" height="56">' if icon_path else ""
                    display_name = escape(f"{name}#{tag}" if tag else name)
                    profile_html = (
                        f'<table width="100%" cellpadding="12" style="background:{COLOR_BG_CARD};"><tr>'
                        f'<td width="64">{avatar}</td><td><span style="color:#a6adc8;">当前账号</span><br>'
                        f'<b style="font-size:20px;">{display_name}</b><br>'
                        f'<span style="color:#a6adc8;">等级 {level} · 经验 {xpnow} / {xpnext}</span></td>'
                        '</tr></table>'
                    )
                    if user_puuid:
                        history_task = asyncio.create_task(
                            fetch_my_recent_matches(connection, user_puuid, name, tag, profile_html)
                        )
                    break
            except Exception as e:
                print(f"[home] 召唤师资料读取失败: {e}")
            await asyncio.sleep(1)
        if not history_task:
            main_window.home_page_ready.emit(
                connection, HistoryPage("", "", error="暂时无法读取已登录的账号资料。")
            )
        try:
            await monitor_game_flow(connection, user_puuid)
        finally:
            if history_task:
                history_task.cancel()
                await asyncio.gather(history_task, return_exceptions=True)
    except Exception as e:
        print(f"[monitor] 客户端会话失败: {e}")
    finally:
        await disconnect(connection)


def run_monitor():
    while not monitor_stop.is_set():
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            connector = Connector(loop=loop)
            connector.ready(connect)
            connector.close(disconnect)
            connector.start()
        except Exception as e:
            print(f"[monitor] 正在重试客户端连接: {e}")
        finally:
            if not loop.is_closed():
                loop.close()
        monitor_stop.wait(1)


async def run_background_job(connection, coroutine):
    if connection is not active_connection:
        coroutine.close()
        return
    task = asyncio.current_task()
    background_jobs.add(task)
    try:
        await coroutine
    except Exception as error:
        print(f"[background] 操作失败: {error}")
    finally:
        background_jobs.discard(task)


# ================= PySide6 UI =================
MODERN_QSS = f"""
#central {{
    background: {COLOR_BG_MAIN};
}}
QFrame#searchBar {{
    background: #222537;
    border-bottom: 1px solid #373d55;
}}
QLabel#searchLabel {{
    color: {COLOR_TEXT_MAIN};
    font-size: 14px;
    font-weight: bold;
}}
QLineEdit#searchInput {{
    background: #181a28;
    border: 1px solid #4d5576;
    border-radius: 8px;
    padding: 0 12px;
    color: {COLOR_TEXT_MAIN};
    font-size: 14px;
    selection-background-color: {COLOR_ACCENT};
    selection-color: {COLOR_BG_MAIN};
    placeholder-text-color: #a5aecf;
}}
QLineEdit#searchInput:focus {{
    border: 1px solid {COLOR_ACCENT};
}}
QPushButton#searchBtn {{
    background: {COLOR_ACCENT};
    color: {COLOR_BG_MAIN};
    border: 2px solid {COLOR_ACCENT};
    border-radius: 8px;
    padding: 0 14px;
    font-weight: bold;
    font-size: 14px;
}}
QPushButton#searchBtn:hover {{
    background: #9ab8fa;
}}
QPushButton#searchBtn:pressed {{
    background: #6385ce;
}}
QPushButton#searchBtn:focus {{
    border-color: #e0e7ff;
}}
QPushButton#searchBtn:disabled {{
    background: #30354d;
    color: #a5aecf;
    border-color: #30354d;
}}
QTabWidget::pane {{
    border: none;
    background: transparent;
}}
QTabBar::tab {{
    background: transparent;
    color: #a5aecf;
    border: 1px solid transparent;
    border-bottom-width: 2px;
    border-radius: 7px;
    padding: 8px 16px;
    margin: 8px 4px 8px 0;
    font-size: 14px;
    font-weight: bold;
}}
QTabBar::tab:selected {{
    background: #292f48;
    color: #dbe5ff;
    border-bottom-color: {COLOR_ACCENT};
}}
QTabBar::tab:hover:!selected {{
    background: #202336;
    color: {COLOR_TEXT_MAIN};
}}
QTabBar::tab:focus {{
    border-color: {COLOR_ACCENT};
}}
QFrame#historyBar {{
    background: #222537;
    border: 1px solid #373d55;
    border-radius: 8px;
}}
QPushButton#historyBtn {{
    background: #2b3047;
    color: #dbe5ff;
    border: 1px solid #424a68;
    border-radius: 6px;
    padding: 4px 10px;
    font-size: 13px;
    font-weight: bold;
}}
QPushButton#historyBtn:hover {{
    background: #394367;
    border-color: {COLOR_ACCENT};
}}
QPushButton#historyBtn:pressed {{ background: #292f48; }}
QPushButton#historyBtn:focus {{ border-color: {COLOR_ACCENT}; }}
QPushButton#historyBtn:disabled {{
    background: #222537;
    color: #838eaf;
    border-color: #30364c;
}}
QLabel#historyPage {{
    color: #dbe5ff;
    font-size: 14px;
    font-weight: bold;
}}
QMenu#recentSearchMenu {{
    background: #222537;
    color: {COLOR_TEXT_MAIN};
    border: 1px solid #424a68;
    padding: 4px;
}}
QMenu#recentSearchMenu::item {{ padding: 6px 12px; }}
QMenu#recentSearchMenu::item:selected {{ background: #394367; color: #dbe5ff; }}
QTextBrowser {{
    background: #171923;
    color: {COLOR_TEXT_MAIN};
    border: 1px solid #373d55;
    border-radius: 8px;
    selection-background-color: {COLOR_ACCENT};
    selection-color: {COLOR_BG_MAIN};
    placeholder-text-color: #a5aecf;
}}
QTextBrowser:focus {{
    border-color: {COLOR_ACCENT};
}}
QScrollBar:horizontal {{
    height: 10px;
    background: transparent;
}}
QScrollBar::handle:horizontal {{
    background: #565f82;
    min-width: 26px;
    border-radius: 5px;
}}
QScrollBar:vertical {{
    background: transparent;
    width: 10px;
}}
QScrollBar::handle:vertical {{
    background: #565f82;
    min-height: 26px;
    border-radius: 5px;
}}
QScrollBar::handle:hover {{
    background: #7986af;
}}
QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal {{ width: 0px; border: none; background: transparent; }}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height: 0px; border: none; background: transparent; }}
QScrollBar::add-page, QScrollBar::sub-page {{ background: none; }}
QFrame#autoPanel {{
    background: {COLOR_BG_CARD};
    border-radius: 8px;
    border: 1px solid #373d55;
}}
QFrame#bottomBar {{
    background: {COLOR_BG_CARD};
    border-top: 1px solid #373d55;
}}
QLabel#connectionStatus {{
    color: #a5aecf;
    font-size: 13px;
}}
QCheckBox {{
    color: {COLOR_TEXT_MAIN};
    font-size: 13px;
    spacing: 8px;
    padding: 4px;
    border: 1px solid transparent;
    border-radius: 5px;
}}
QCheckBox:focus {{ border-color: {COLOR_ACCENT}; }}
QCheckBox:disabled {{ color: #a5aecf; }}
QComboBox {{
    background: {COLOR_BG_MAIN};
    color: {COLOR_TEXT_MAIN};
    border: 1px solid #4d5576;
    border-radius: 6px;
    padding: 2px 10px;
    font-size: 13px;
}}
QComboBox:hover, QComboBox:focus {{ border-color: {COLOR_ACCENT}; }}
QComboBox QLineEdit {{
    color: {COLOR_TEXT_MAIN};
    placeholder-text-color: #a5aecf;
}}
QComboBox QAbstractItemView {{
    background: {COLOR_BG_CARD};
    color: {COLOR_TEXT_MAIN};
    selection-background-color: {COLOR_ACCENT};
    selection-color: {COLOR_BG_MAIN};
    border: 1px solid #4d5576;
}}
"""

class MainWindow(QMainWindow):
    search_page_ready = Signal(object, object, object)
    home_page_ready = Signal(object, object)
    match_detail_ready = Signal(object, object, object, str)
    loop_ready = Signal()
    switch_to_monitor_tab = Signal()

    def __init__(self):
        super().__init__()
        global main_window
        main_window = self
        self.search_page_ready.connect(self._receive_search_page)
        self.home_page_ready.connect(self._receive_home_page)
        self.match_detail_ready.connect(self._receive_match_detail)
        self.loop_ready.connect(self.on_loop_ready)
        self.switch_to_monitor_tab.connect(self.on_switch_to_monitor)
        self.setWindowTitle("清梦助手 v0.4")
        icon_path = Path(__file__).resolve().with_name("imgs") / "qingmeng-icon-v2.ico"
        app_icon = QIcon(str(icon_path))
        if not app_icon.isNull():
            QApplication.setWindowIcon(app_icon)
            self.setWindowIcon(app_icon)
        self.setFont(QFont("Microsoft YaHei", 10))
        self.setMinimumSize(610, 400)
        available = self.screen().availableGeometry()
        self.resize(min(1080, available.width() - 48), min(760, available.height() - 48))
        central_widget = QWidget()
        central_widget.setObjectName("central")
        self.setCentralWidget(central_widget)

        main_layout = QVBoxLayout(central_widget)
        main_layout.setContentsMargins(0, 0, 0, 0)
        main_layout.setSpacing(0)
        
        search_bar = QFrame()
        search_bar.setObjectName("searchBar")
        search_layout = QHBoxLayout(search_bar)
        search_layout.setContentsMargins(18, 10, 18, 10)
        search_layout.setSpacing(10)

        search_label = QLabel("玩家 ID")
        search_label.setObjectName("searchLabel")
        search_layout.addWidget(search_label)

        self.search_input = QLineEdit()
        self.search_input.setObjectName("searchInput")
        self.search_input.setAccessibleName("玩家 ID")
        self.search_input.setPlaceholderText("名字#编号")
        self.search_input.setToolTip("输入完整玩家 ID，按 Enter 查询。按 Ctrl+F 返回搜索框。")
        self.search_input.setClearButtonEnabled(True)
        self.search_input.setMinimumHeight(36)
        self.search_input.setMaximumWidth(480)
        search_label.setBuddy(self.search_input)
        search_layout.addWidget(self.search_input, 1)

        self.search_btn = QPushButton("查询战绩")
        self.search_btn.setObjectName("searchBtn")
        self.search_btn.setMinimumHeight(36)
        self.search_btn.setEnabled(False)
        self.search_btn.clicked.connect(self.start_search)
        self.search_input.returnPressed.connect(self.start_search)
        search_layout.addWidget(self.search_btn)
        search_layout.addStretch()
        main_layout.addWidget(search_bar)

        tab_container = QWidget()
        tab_layout = QVBoxLayout(tab_container)
        tab_layout.setContentsMargins(18, 0, 18, 12)
        self.tab_widget = QTabWidget()
        self.tab_widget.tabBar().setExpanding(False)
        tab_layout.addWidget(self.tab_widget)
        main_layout.addWidget(tab_container, 1)
        
        home_widget = QWidget()
        home_layout = QVBoxLayout(home_widget)
        home_layout.setContentsMargins(0, 0, 0, 0)
        home_layout.setSpacing(10)
        
        auto_panel = QFrame()
        auto_panel.setObjectName("autoPanel")
        auto_layout = QHBoxLayout(auto_panel)
        auto_layout.setContentsMargins(12, 10, 12, 10)
        auto_layout.setSpacing(8)

        self.auto_pick_cb = QCheckBox("自动选择英雄")
        self.auto_pick_combo = QComboBox()
        self.auto_pick_combo.setEditable(True)
        self.auto_pick_combo.setAccessibleName("自动选择的英雄")
        self.auto_pick_combo.setMinimumSize(108, 34)
        self.auto_pick_combo.setMaximumWidth(200)
        self.auto_pick_combo.lineEdit().setPlaceholderText("选择英雄")

        self.auto_ban_cb = QCheckBox("自动禁用英雄")
        self.auto_ban_combo = QComboBox()
        self.auto_ban_combo.setEditable(True)
        self.auto_ban_combo.setAccessibleName("自动禁用的英雄")
        self.auto_ban_combo.setMinimumSize(108, 34)
        self.auto_ban_combo.setMaximumWidth(200)
        self.auto_ban_combo.lineEdit().setPlaceholderText("选择英雄")

        champ_names = sorted(set(champion_map.values()))
        self.auto_pick_combo.addItems([""] + champ_names)
        self.auto_ban_combo.addItems([""] + champ_names)
        
        pick_completer = QCompleter(champ_names, self.auto_pick_combo)
        pick_completer.setFilterMode(Qt.MatchContains)
        self.auto_pick_combo.setCompleter(pick_completer)
        
        ban_completer = QCompleter(champ_names, self.auto_ban_combo)
        ban_completer.setFilterMode(Qt.MatchContains)
        self.auto_ban_combo.setCompleter(ban_completer)
        
        auto_layout.addWidget(self.auto_pick_cb)
        auto_layout.addWidget(self.auto_pick_combo, 1)
        auto_layout.addSpacing(16)
        auto_layout.addWidget(self.auto_ban_cb)
        auto_layout.addWidget(self.auto_ban_combo, 1)
        auto_layout.addStretch()

        home_layout.addWidget(auto_panel)
        self.home_text = self.create_browser(
            "连接游戏客户端后，这里会显示你的账号和近期战绩。", clickable=True
        )
        home_layout.addWidget(self.home_text, 1)
        self.tab_widget.addTab(home_widget, "大厅总览")

        self.monitor_text = self.create_browser(
            "进入选人阶段后，这里会显示能获取的阵容和近期表现。", clickable=True
        )
        self.tab_widget.addTab(self.monitor_text, "当前对局")
        
        search_widget = QWidget()
        search_page_layout = QVBoxLayout(search_widget)
        search_page_layout.setContentsMargins(0, 0, 0, 0)
        search_page_layout.setSpacing(6)

        history_bar = QFrame()
        history_bar.setObjectName("historyBar")
        history_layout = QHBoxLayout(history_bar)
        history_layout.setContentsMargins(10, 5, 12, 5)
        history_layout.setSpacing(6)

        self.search_back_btn = QPushButton("← 返回")
        self.search_back_btn.setObjectName("historyBtn")
        self.search_back_btn.setEnabled(False)
        self.search_back_btn.setToolTip("查看上一个战绩（Alt+←）")
        self.search_back_btn.clicked.connect(self.back_search)
        history_layout.addWidget(self.search_back_btn)

        self.search_forward_btn = QPushButton("前进 →")
        self.search_forward_btn.setObjectName("historyBtn")
        self.search_forward_btn.setEnabled(False)
        self.search_forward_btn.setToolTip("查看下一个战绩（Alt+→）")
        self.search_forward_btn.clicked.connect(self.forward_search)
        history_layout.addWidget(self.search_forward_btn)

        self.search_page_label = QLabel("浏览记录")
        self.search_page_label.setObjectName("historyPage")
        self.search_page_label.setTextFormat(Qt.PlainText)
        self.search_page_label.setContentsMargins(8, 0, 0, 0)
        page_label_policy = self.search_page_label.sizePolicy()
        page_label_policy.setHorizontalPolicy(page_label_policy.Policy.Ignored)
        self.search_page_label.setSizePolicy(page_label_policy)
        history_layout.addWidget(self.search_page_label, 1)

        self.search_recent_btn = QPushButton("最近查看")
        self.search_recent_btn.setObjectName("historyBtn")
        self.search_recent_btn.setEnabled(False)
        self.search_recent_btn.setToolTip("打开之前查看过的玩家")
        self.search_recent_btn.clicked.connect(self.show_recent_searches)
        history_layout.addWidget(self.search_recent_btn)
        search_page_layout.addWidget(history_bar)

        self.search_result_text = self.create_browser("输入完整的玩家 ID，或从阵容点开战绩。", clickable=True)
        search_page_layout.addWidget(self.search_result_text, 1)
        self.tab_widget.addTab(search_widget, "战绩查询")

        self.history_back_shortcut = QShortcut(QKeySequence("Alt+Left"), search_widget)
        self.history_back_shortcut.setContext(Qt.WidgetWithChildrenShortcut)
        self.history_back_shortcut.activated.connect(self.back_search)
        self.history_forward_shortcut = QShortcut(QKeySequence("Alt+Right"), search_widget)
        self.history_forward_shortcut.setContext(Qt.WidgetWithChildrenShortcut)
        self.history_forward_shortcut.activated.connect(self.forward_search)

        self.rune_browser = self.create_browser(
            "在客户端选中英雄后，这里会显示符文和出装入口。", clickable=True
        )
        self.tab_widget.addTab(self.rune_browser, "符文出装")

        bottom_bar = QFrame()
        bottom_bar.setObjectName("bottomBar")
        bottom_layout = QHBoxLayout(bottom_bar)
        bottom_layout.setContentsMargins(18, 8, 18, 8)
        
        self.auto_accept_cb = QCheckBox("自动接受对局")
        self.auto_accept_cb.setChecked(True)
        bottom_layout.addWidget(self.auto_accept_cb)
        
        bottom_layout.addStretch()
        
        self.status_label = QLabel("● 等待英雄联盟客户端")
        self.status_label.setObjectName("connectionStatus")
        bottom_layout.addWidget(self.status_label)
        
        main_layout.addWidget(bottom_bar)

        self.setStyleSheet(MODERN_QSS)
        self.connection = None
        self.search_shortcut = QShortcut(QKeySequence.StandardKey.Find, self)
        self.search_shortcut.activated.connect(self._focus_search)
        self._init_monitor_controls()
        
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.update_log)
        self.timer.start(100)
        
        self.monitor_thread = threading.Thread(target=run_monitor, daemon=True)
        self.monitor_thread.start()
        
        self.status_timer = QTimer(self)
        self.status_timer.timeout.connect(self.update_status)
        self.status_timer.start(500)

    def _focus_search(self):
        self.search_input.setFocus(Qt.ShortcutFocusReason)
        self.search_input.selectAll()

    def create_browser(self, placeholder, *, clickable=False):
        browser = QTextBrowser()
        browser.setOpenLinks(False)
        browser.setOpenExternalLinks(False)
        browser.setFont(QFont("Microsoft YaHei", 10))
        browser.setPlaceholderText(placeholder)
        browser.document().setDocumentMargin(12)
        browser.document().setDefaultStyleSheet(f"a {{ color: {COLOR_ACCENT}; }}")
        if clickable:
            browser.anchorClicked.connect(lambda url, source=browser: self.handle_link_clicked(url, source))
        return browser

    def _init_monitor_controls(self):
        self.search_pages = []
        self.recent_search_pages = []
        self.search_index = -1
        self.home_page = None
        self.copy_notice = QTimer(self)
        self.copy_notice.setSingleShot(True)
        self.copy_notice.timeout.connect(self.update_status)
        self._sync_monitor_controls()
        for checkbox in (self.auto_accept_cb, self.auto_pick_cb, self.auto_ban_cb):
            checkbox.toggled.connect(self._sync_monitor_controls)
        for combo in (self.auto_pick_combo, self.auto_ban_combo):
            combo.currentTextChanged.connect(self._sync_monitor_controls)

    def _sync_monitor_controls(self):
        self.monitor_controls = (
            self.auto_accept_cb.isChecked(),
            self.auto_pick_combo.currentText().strip() if self.auto_pick_cb.isChecked() else "",
            self.auto_ban_combo.currentText().strip() if self.auto_ban_cb.isChecked() else "",
        )

    def on_loop_ready(self):
        previous = self.connection
        with is_monitoring_lock:
            self.connection = active_connection
        self.search_btn.setEnabled(self.connection is not None)
        if previous is not self.connection:
            for page in set(self.search_pages + self.recent_search_pages + [self.home_page]) - {None}:
                if page.loading:
                    page.loading = False
                    page.error = "客户端连接已中断。重新查询可再试一次。"
                for row in page.rows.values():
                    row.loading = False
            if self.connection is not None:
                self.home_page = None
                self.home_text.setHtml(status_message(COLOR_ACCENT, "正在读取账号和近期战绩…"))
            elif self.home_page is not None:
                self._render_home()
            self._render_search()
        self.update_status()

    def _submit(self, coroutine):
        with is_monitoring_lock:
            loop = monitor_loop
            available = active_connection is not None and self.connection is active_connection
            if loop is not None and available:
                try:
                    scheduled = run_background_job(self.connection, coroutine)
                    asyncio.run_coroutine_threadsafe(scheduled, loop)
                    return True
                except RuntimeError:
                    scheduled.close()
        coroutine.close()
        return False

    def _current_search_page(self):
        return self.search_pages[self.search_index] if self.search_index >= 0 else None

    def _show_search_page(self, index):
        previous = self._current_search_page()
        if previous is not None:
            previous.scroll = self.search_result_text.verticalScrollBar().value()
        self.search_index = index
        self.tab_widget.setCurrentIndex(2)
        self._render_search(preserve_scroll=False)

    def back_search(self):
        if self.search_index > 0:
            self._show_search_page(self.search_index - 1)

    def forward_search(self):
        if self.search_index + 1 < len(self.search_pages):
            self._show_search_page(self.search_index + 1)

    def show_recent_searches(self):
        menu = QMenu(self)
        menu.setObjectName("recentSearchMenu")
        actions = {}
        seen = set()
        for page in reversed(self.recent_search_pages):
            if page.error:
                continue
            identity = (page.puuid or page.display_name, page.queue_id)
            if identity in seen:
                continue
            seen.add(identity)
            queue_name = QUEUE_NAMES.get(int(page.queue_id)) if page.queue_id and page.queue_id.isdecimal() else None
            label = f"{page.display_name} · {queue_name}" if queue_name else page.display_name
            action = menu.addAction(label.replace("&", "&&"))
            action.setCheckable(True)
            action.setChecked(page is self._current_search_page())
            actions[action] = page
        if actions:
            position = self.search_recent_btn.mapToGlobal(self.search_recent_btn.rect().bottomLeft())
            selected = actions.get(menu.exec(position))
            if selected is not None:
                self._visit_search_page(selected)
        menu.deleteLater()

    def _open_search_page(self, name, tag, puuid="", queue_id=None):
        current = self._current_search_page()
        queue_id = str(queue_id) if queue_id is not None else None
        if puuid:
            cached = next((page for page in reversed(self.recent_search_pages)
                           if page.puuid == puuid and page.queue_id == queue_id and not page.error), None)
        else:
            cached = current if current and current.loading and (current.name, current.tag) == (name, tag) else None
        page = cached if cached is not None else HistoryPage(name, tag, puuid, queue_id, loading=True)
        self._visit_search_page(page, load=cached is None)

    def _visit_search_page(self, page, *, load=False):
        if page in self.recent_search_pages:
            self.recent_search_pages.remove(page)
        self.recent_search_pages.append(page)
        del self.recent_search_pages[:-30]
        current = self._current_search_page()
        if current is page:
            self.tab_widget.setCurrentIndex(2)
            self._render_search()
            return

        if current is not None:
            current.scroll = self.search_result_text.verticalScrollBar().value()
        del self.search_pages[self.search_index + 1:]
        self.search_pages.append(page)
        if len(self.search_pages) > 30:
            del self.search_pages[0]
        self.search_index = len(self.search_pages) - 1
        if load and not self._submit(load_search_page(self.connection, page)):
            page.loading = False
            page.error = "请先连接英雄联盟客户端。"
        self.tab_widget.setCurrentIndex(2)
        self._render_search(preserve_scroll=False)

    def _receive_search_page(self, connection, page, result):
        if connection is not self.connection or connection is not active_connection:
            return
        if page not in self.search_pages and page not in self.recent_search_pages:
            return
        page.puuid, page.rank_html, page.rating_html, page.rows, page.error = result
        page.loading = False
        if page is self._current_search_page():
            self._render_search()

    def _receive_home_page(self, connection, page):
        if connection is self.connection and connection is active_connection:
            self.home_page = page
            self._render_home(preserve_scroll=False)

    def _render_search(self, preserve_scroll=True):
        self.search_back_btn.setEnabled(self.search_index > 0)
        self.search_forward_btn.setEnabled(0 <= self.search_index < len(self.search_pages) - 1)
        self.search_recent_btn.setEnabled(any(not page.error for page in self.recent_search_pages))
        page = self._current_search_page()
        if page is None:
            self.search_page_label.setText("战绩查询")
            self.search_page_label.setToolTip("")
            self.search_result_text.clear()
            return
        self.search_page_label.setText(page.display_name)
        self.search_page_label.setToolTip(page.display_name)
        self._render_history(self.search_result_text, page, preserve_scroll)

    def _render_home(self, preserve_scroll=True):
        self._render_history(self.home_text, self.home_page, preserve_scroll, home=True)

    def _render_history(self, browser, page, preserve_scroll, *, home=False):
        scroll = browser.verticalScrollBar().value() if preserve_scroll else page.scroll
        sections = []
        if home:
            sections.append(page.header_html)
            if page.puuid:
                link = player_link("player", page.name, page.tag, page.puuid)
                sections.append(
                    f'<p style="margin:12px 0;"><b>我的最近战绩</b>　<a href="{link}">打开我的战绩页</a></p>'
                )
        if page.loading:
            sections.append(status_message(COLOR_ACCENT, "正在读取近期战绩…"))
        elif page.error:
            sections.extend((page.rank_html, status_message(COLOR_WARN, page.error)))
        else:
            sections.extend((page.rating_html, page.rank_html))
            if page.rows and not home:
                sections.append('<h3 style="margin:14px 0 8px;">最近对局</h3>')
            if not page.rows:
                sections.append(status_message(COLOR_TEXT_SUB, "暂无可展示的对局记录。"))
            for row in page.rows.values():
                sections.append(row.detail_html if row.expanded else row.summary_html)
                if row.loading:
                    sections.append(status_message(COLOR_TEXT_SUB, "正在读取对局详情…"))
                elif row.error:
                    sections.append(status_message(COLOR_WARN, row.error))
        browser.setHtml("<html><body>" + "\n".join(sections) + "</body></html>")
        browser.verticalScrollBar().setValue(scroll)

    def start_search(self):
        full_text = self.search_input.text().strip().replace("＃", "#")
        name, mark, tag = full_text.rpartition("#")
        if not mark or not name.strip() or not tag.strip():
            self.tab_widget.setCurrentIndex(2)
            self.search_page_label.setText("请输入完整的 Riot ID，例如 清梦#1234")
            self.search_page_label.setToolTip("")
            self.search_input.setFocus()
            return
        self._open_search_page(name.strip(), tag.strip())

    def handle_link_clicked(self, url, source=None):
        link = urlsplit(bytes(url.toEncoded()).decode("ascii", errors="replace"))
        if link.scheme in ("https", "http"):
            import webbrowser
            webbrowser.open(url.toString())
            return
        if link.scheme != "action":
            return

        action, _, value = link.path.partition(":")
        if action in {"player", "copy"}:
            query = parse_qs(link.query)
            name = query.get("name", [""])[0]
            tag = query.get("tag", [""])[0]
            puuid = query.get("puuid", [""])[0]
            queue_id = query.get("queue", [None])[0]
            if action == "player" and puuid:
                self._open_search_page(name or "召唤师", tag, puuid, queue_id)
            elif action == "copy" and name and tag:
                full = f"{name}#{tag}"
                QApplication.clipboard().setText(full)
                self.status_label.setText(f"已复制 {full}")
                self.status_label.setStyleSheet(f"color: {COLOR_SUCCESS}; font-size: 13px;")
                self.copy_notice.start(2500)
        elif action.startswith("toggle_match/"):
            game_id = action.split("/", 1)[1]
            if game_id.isdecimal() and source in (self.home_text, self.search_result_text):
                page = self.home_page if source is self.home_text else self._current_search_page()
                if page is not None:
                    self._toggle_match(page, int(game_id))
        elif action == "import_rune" and self.connection:
            champion = unquote(value)
            name, ok = QInputDialog.getText(self, "一键保存符文", "保存为", QLineEdit.Normal, f"{champion} - 常用符文")
            if ok and name.strip():
                self._submit(self._do_import_rune(self.connection, name.strip(), champion))
        elif action in {"apply_rune", "delete_rune"} and value.isdecimal():
            index = int(value)
            saved = get_saved_runes()
            if index < len(saved):
                if action == "delete_rune":
                    try:
                        delete_rune(index)
                    except OSError as e:
                        QMessageBox.information(self, "提示", f"删除符文失败：{e}")
                    else:
                        self._refresh_opgg_view()
                elif self.connection:
                    rune = saved[index]
                    self._submit(self._do_apply_rune(self.connection, rune["name"], rune["primary"], rune["sub"], rune["perks"]))

    def _toggle_match(self, page, game_id):
        row = page.rows.get(game_id)
        if row is None or row.loading:
            return
        row.error = ""
        if row.detail_html:
            row.expanded = not row.expanded
        else:
            row.loading = self._submit(load_match_detail(self.connection, page, game_id, row))
            if not row.loading:
                row.error = "连接英雄联盟客户端后，可查看这场对局的详情。"
        self._refresh_history_page(page)

    def _receive_match_detail(self, connection, page, game_id, detail):
        if connection is not self.connection or connection is not active_connection:
            return
        if page is not self.home_page and page not in self.search_pages and page not in self.recent_search_pages:
            return
        row = page.rows[game_id]
        row.loading = False
        row.detail_html = detail
        row.expanded = bool(detail)
        if not detail:
            row.error = "暂时无法获取详情，点击展开可重试。"
        self._refresh_history_page(page)

    def _refresh_history_page(self, page):
        if page is self.home_page:
            self._render_home()
        elif page is self._current_search_page():
            self._render_search()

    def _refresh_opgg_view(self):
        if last_my_champion_id and self.connection:
            self._submit(update_opgg_data(last_my_champion_id, self.connection))

    async def _do_apply_rune(self, connection, name, primary, sub, perks):
        success, message = await apply_rune_to_client(connection, name, primary, sub, perks)
        gui_print("alert", f"{'符文应用成功' if success else '符文应用失败'}\n{message}")

    async def _do_import_rune(self, connection, name, champion_name):
        try:
            response = await connection.request("get", "/lol-perks/v1/currentpage", timeout=5)
            if response.status != 200:
                gui_print("alert", "暂时无法读取客户端当前符文。")
                return
            page = await response.json()
            perks = page.get("selectedPerkIds", [])
            if len(perks) != 9:
                gui_print("alert", "请点满 9 个符文后再抓取。")
                return
            save_rune(name, champion_name, page.get("primaryStyleId"), page.get("subStyleId"), perks)
            gui_print("alert", "已抓取并保存符文到本地。")
            if last_my_champion_id and connection is active_connection:
                await update_opgg_data(last_my_champion_id, connection)
        except Exception as e:
            gui_print("alert", f"保存符文失败：{e}")

    def on_switch_to_monitor(self):
        self.tab_widget.setCurrentIndex(1)

    def update_log(self):
        browsers = {
            "monitor": self.monitor_text,
            "rune": self.rune_browser,
        }
        scroll_targets = {target: browser.verticalScrollBar().value() for target, browser in browsers.items()}
        for _ in range(150):
            try:
                target, line = log_queue.get_nowait()
            except queue.Empty:
                break
            if target == "alert":
                QMessageBox.information(self, "提示", line)
                continue

            browser = browsers[target]
            scroll = browser.verticalScrollBar()
            clean_line = line.rstrip("\n")
            if clean_line in {"CLEAR", "CLEAR_TEAM"}:
                scroll_targets[target] = 0
                browser.clear()
            else:
                browser.append(clean_line if clean_line.lstrip().startswith("<") else html_text(clean_line))
        for target, browser in browsers.items():
            scroll = browser.verticalScrollBar()
            scroll.setValue(scroll_targets[target])

    def update_status(self):
        if self.copy_notice.isActive():
            return
        with is_monitoring_lock:
            monitoring = is_monitoring
        text = "● 客户端已连接" if monitoring else "● 等待英雄联盟客户端"
        if self.status_label.text() != text:
            self.status_label.setText(text)
            color = COLOR_SUCCESS if monitoring else "#a5aecf"
            self.status_label.setStyleSheet(f"color: {color}; font-size: 13px;")

    def closeEvent(self, event):
        monitor_stop.set()
        super().closeEvent(event)


if __name__ == "__main__":
    app = QApplication(sys.argv)
    window = MainWindow()
    window.show()
    sys.exit(app.exec())
