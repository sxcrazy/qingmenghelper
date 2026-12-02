"""从 LCU 最近战绩计算同一队列内的表现分。"""

import math


MAX_MATCHES = 20
MIN_GAMES = 5
REMAKE_SECONDS = 300
QUEUE_LABELS = {
    420: "单排/双排",
    440: "灵活排位",
    430: "匹配模式",
    480: "快速模式",
    450: "极地大乱斗",
    2400: "海克斯大乱斗",
}
ARAM_QUEUES = {450, 2400}

# 这些是用于换算表现分的固定刻度，不是服务器的玩家百分位。
RIFT_PARTICIPATION = ((0.0, 0), (0.20, 25), (0.40, 50), (0.65, 75), (0.95, 100))
ARAM_PARTICIPATION = ((0.0, 0), (0.55, 25), (0.95, 50), (1.40, 75), (2.00, 100))
RIFT_SURVIVAL = ((0.0, 100), (0.12, 80), (0.22, 60), (0.34, 30), (0.55, 0))
ARAM_SURVIVAL = ((0.0, 100), (0.20, 90), (0.35, 65), (0.50, 40), (0.80, 0))
LANE_FARM = ((0.0, 0), (3.0, 25), (5.0, 50), (7.0, 75), (9.0, 100))
JUNGLE_FARM = ((0.0, 0), (2.0, 25), (3.5, 50), (5.0, 75), (7.0, 100))
SUPPORT_VISION = ((0.0, 0), (0.55, 25), (1.1, 50), (1.6, 75), (2.2, 100))
POSITION_LABELS = {
    "TOP": "上路",
    "JUNGLE": "打野",
    "MIDDLE": "中路",
    "BOTTOM": "下路",
    "UTILITY": "辅助",
}
POSITION_ALIASES = {"MID": "MIDDLE", "BOT": "BOTTOM", "SUPPORT": "UTILITY"}


def _number(value):
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) and number >= 0 else None


def _identifier(value):
    if not isinstance(value, (str, int)) or isinstance(value, bool):
        return None
    text = str(value).strip()
    return text if text and text != "0" else None


def _objects(value):
    if not isinstance(value, (list, tuple)):
        return []
    return [entry for entry in value if isinstance(entry, dict)]


def participant_players(match):
    """按 participantId 连接对局参与者和账号信息。"""
    if not isinstance(match, dict):
        return
    participants = _objects(match.get("participants"))
    identities = [entry for entry in _objects(match.get("participantIdentities"))
                  if isinstance(entry.get("player"), dict)]
    players_by_id = {
        _identifier(entry.get("participantId")): entry["player"] for entry in identities
        if _identifier(entry.get("participantId")) is not None
    }
    for participant in participants:
        participant_id = _identifier(participant.get("participantId"))
        player = players_by_id.get(participant_id, {})
        if len(participants) == len(identities) == 1 and not player:
            identity_id = _identifier(identities[0].get("participantId"))
            if participant_id is None or identity_id is None:
                player = identities[0]["player"]
        if participant.get("puuid") and not player.get("puuid"):
            player = {**player, "puuid": participant["puuid"]}
        yield participant, player


def find_player_participant(match, puuid):
    """找出指定 PUUID 的战绩。兼容省略账号字段的单参与者历史记录。"""
    if not isinstance(puuid, str) or not puuid:
        return None

    entries = list(participant_players(match))
    for participant, player in entries:
        participant_puuid = participant.get("puuid")
        identity_puuid = player.get("puuid")
        if (participant_puuid == puuid or identity_puuid == puuid) and (
            participant_puuid in (None, "", puuid) and identity_puuid in (None, "", puuid)
        ):
            return participant

    if len(entries) != 1:
        return None
    participant, player = entries[0]
    if participant.get("puuid") or player.get("puuid"):
        return None

    identities = _objects(match.get("participantIdentities"))
    if any(isinstance(entry.get("player"), dict) and entry["player"].get("puuid")
           for entry in identities):
        return None
    participant_id = _identifier(participant.get("participantId"))
    identity_ids = {_identifier(entry.get("participantId")) for entry in identities} - {None}
    if participant_id and identity_ids and participant_id not in identity_ids:
        return None
    return participant


def _normalize_position(value):
    if not isinstance(value, str):
        return ""
    position = value.strip().upper()
    return POSITION_ALIASES.get(position, position)


def _position(participant):
    for key in ("teamPosition", "individualPosition"):
        position = _normalize_position(participant.get(key))
        if position in POSITION_LABELS:
            return position

    timeline = participant.get("timeline")
    if not isinstance(timeline, dict):
        return None
    lane = _normalize_position(timeline.get("lane"))
    if lane in ("TOP", "JUNGLE", "MIDDLE", "UTILITY"):
        return lane
    if lane == "BOTTOM":
        role = _normalize_position(timeline.get("role"))
        return {"DUO_CARRY": "BOTTOM", "DUO_SUPPORT": "UTILITY"}.get(role)
    return None


def _curve_score(value, points):
    for (left, low), (right, high) in zip(points, points[1:]):
        if value <= right:
            return low + (high - low) * (value - left) / (right - left)
    return points[-1][1]


def _position_metric(participant, stats, minutes):
    position = _position(participant)
    if position == "UTILITY":
        value = _number(stats.get("visionScore"))
        curve, label = SUPPORT_VISION, "视野分"
    elif position == "JUNGLE":
        value = _number(stats.get("neutralMinionsKilled"))
        curve, label = JUNGLE_FARM, "野怪"
    elif position in ("TOP", "MIDDLE", "BOTTOM"):
        lane_cs = _number(stats.get("totalMinionsKilled"))
        jungle_cs = _number(stats.get("neutralMinionsKilled"))
        value = lane_cs + jungle_cs if lane_cs is not None and jungle_cs is not None else None
        curve, label = LANE_FARM, "补刀"
    else:
        return None
    if value is None:
        return None
    rate = value / minutes
    return position, label, rate, _curve_score(rate, curve)


def _collect_matches(matches, puuid):
    buckets = {queue_id: [] for queue_id in QUEUE_LABELS}
    seen_ids = set()
    if not isinstance(matches, (list, tuple)):
        return buckets

    for match in _objects(matches[:MAX_MATCHES]):
        queue_id = _number(match.get("queueId"))
        duration = _number(match.get("gameDuration"))
        if queue_id not in buckets or duration is None or duration < REMAKE_SECONDS or match.get("isRemake") is True:
            continue
        game_id = _identifier(match.get("gameId"))
        if game_id is not None and game_id in seen_ids:
            continue
        participant = find_player_participant(match, puuid)
        if participant is None:
            continue
        stats = participant.get("stats", participant)
        if not isinstance(stats, dict):
            continue
        kills, deaths, assists = (_number(stats.get(key)) for key in ("kills", "deaths", "assists"))
        if any(value is None for value in (kills, deaths, assists)):
            continue
        fight_count = kills + assists
        if not math.isfinite(fight_count):
            continue

        minutes = duration / 60
        win = stats.get("win")
        position_metric = None if queue_id in ARAM_QUEUES else _position_metric(participant, stats, minutes)
        buckets[queue_id].append({
            "fights": fight_count / minutes,
            "deaths": deaths / minutes,
            "kda": fight_count / max(deaths, 1),
            "win": win if isinstance(win, bool) else None,
            "position_metric": position_metric,
        })
        if game_id is not None:
            seen_ids.add(game_id)
    return buckets


def _sample_queue(buckets, preferred_queue_id):
    preferred = _number(preferred_queue_id)
    if preferred in buckets and len(buckets[preferred]) >= MIN_GAMES:
        return int(preferred)
    for queue_id, games in buckets.items():
        if len(games) >= MIN_GAMES:
            return queue_id
    if preferred in buckets and buckets[preferred]:
        return int(preferred)
    if any(buckets.values()):
        return max(buckets, key=lambda queue_id: len(buckets[queue_id]))
    return None


def _mean(values):
    return sum(values) / len(values)


def _describe_position(games, queue_id):
    if queue_id in ARAM_QUEUES:
        return None, "乱斗模式无固定分路"
    metrics = [game["position_metric"] for game in games if game["position_metric"] is not None]
    if len(metrics) < max(MIN_GAMES, (len(games) + 1) // 2):
        return None, f"有位置数据 {len(metrics)}/{len(games)} 场"

    description = []
    for position, position_name in POSITION_LABELS.items():
        position_games = [metric for metric in metrics if metric[0] == position]
        if position_games:
            average = _mean([metric[2] for metric in position_games])
            description.append(f"{position_name}{position_games[0][1]} {average:.2f}/分")
    description.append(f"覆盖 {len(metrics)}/{len(games)} 场")
    return _mean([metric[3] for metric in metrics]), " · ".join(description)


def _grade(score):
    if score is None:
        return "样本不足", "#e0af68"
    if score >= 80:
        return "近期表现突出", "#9ece6a"
    if score >= 65:
        return "近期表现良好", "#7dcfff"
    if score >= 50:
        return "近期表现中等", "#a6adc8"
    return "近期表现偏低", "#e0af68"


def rate_recent_matches(matches, puuid, preferred_queue_id=None):
    """返回表格可用的评分、真实样本范围及各维度依据。"""
    buckets = _collect_matches(matches, puuid)
    queue_id = _sample_queue(buckets, preferred_queue_id)
    if queue_id is None:
        return {
            "score": None, "tag": "暂无可用战绩", "color": "#a6adc8",
            "win_rate": None, "kda": None, "queue_id": None, "sample_count": 0,
            "sample_label": "暂无可用样本", "details": (),
        }

    games = buckets[queue_id]
    game_count = len(games)
    aram = queue_id in ARAM_QUEUES
    fights = [game["fights"] for game in games]
    deaths = [game["deaths"] for game in games]
    wins = [game["win"] for game in games if game["win"] is not None]
    win_rate = 100 * _mean(wins) if wins else None

    fight_curve = ARAM_PARTICIPATION if aram else RIFT_PARTICIPATION
    death_curve = ARAM_SURVIVAL if aram else RIFT_SURVIVAL
    position_score, position_text = _describe_position(games, queue_id)
    personal_dimensions = [
        ("参战贡献", _mean([_curve_score(value, fight_curve) for value in fights]),
         f"击杀与助攻合计 {_mean(fights):.2f} 次/分钟", 45),
        ("生存表现", _mean([_curve_score(value, death_curve) for value in deaths]),
         f"死亡 {_mean(deaths):.2f} 次/分钟", 15 if aram else 25),
        ("位置贡献", position_score, position_text, 20),
    ]
    sufficient = game_count >= MIN_GAMES
    count_win = len(wins) >= max(MIN_GAMES, (game_count + 1) // 2)
    personal_weight = sum(weight for _, subscore, _, weight in personal_dimensions if subscore is not None)
    personal_share = 90 if count_win else 100
    details = []
    total = 0
    for label, subscore, description, weight in personal_dimensions:
        effective_weight = personal_share * weight / personal_weight if sufficient and subscore is not None else 0
        if effective_weight:
            total += subscore * effective_weight / 100
        details.append({
            "label": label,
            "score": round(subscore, 1) if effective_weight else None,
            "text": description,
            "weight": round(effective_weight, 1),
        })

    win_text = f"{sum(wins)} 胜 {len(wins) - sum(wins)} 负" if wins else "暂无胜负数据"
    if wins and len(wins) < game_count:
        win_text += f" · 覆盖 {len(wins)}/{game_count} 场"
    details.append({
        "label": "对局胜负", "score": round(win_rate, 1) if count_win else None,
        "text": win_text, "weight": 10 if count_win else 0,
    })
    if count_win:
        total += win_rate / 10

    score = round(total, 1) if sufficient else None
    tag, color = _grade(score)
    return {
        "score": score,
        "tag": tag,
        "color": color,
        "win_rate": win_rate,
        "kda": _mean([game["kda"] for game in games]),
        "queue_id": queue_id,
        "sample_count": game_count,
        "sample_label": f"{QUEUE_LABELS[queue_id]} · {game_count} 场",
        "details": tuple(details),
    }
