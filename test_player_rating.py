import unittest

from player_rating import find_player_participant, rate_recent_matches


def make_match(game_id, queue=420, win=True, *, support=False, duration=1200):
    player = {
        "participantId": 2,
        "stats": {"kills": 2, "deaths": 4, "assists": 10, "win": win},
    }
    if support:
        player["timeline"] = {"lane": "BOTTOM", "role": "DUO_SUPPORT"}
        player["stats"]["visionScore"] = 32
    return {
        "gameId": game_id,
        "queueId": queue,
        "gameDuration": duration,
        "participants": [player, {"participantId": 1, "stats": {}}],
        "participantIdentities": [
            {"participantId": 1, "player": {"puuid": "other"}},
            {"participantId": 2, "player": {"puuid": "player"}},
        ],
    }


class PlayerRatingTest(unittest.TestCase):
    def test_aligns_players_by_id_and_rejects_an_explicit_mismatch(self):
        match = make_match(1)
        self.assertEqual(find_player_participant(match, "player")["participantId"], 2)
        match["participants"].pop()
        self.assertIsNone(find_player_participant(match, "other"))

    def test_different_queues_do_not_make_a_sufficient_sample(self):
        matches = [make_match(i) for i in range(4)] + [make_match(4, queue=440)]
        rating = rate_recent_matches(matches, "player")
        self.assertEqual(rating["sample_count"], 4)
        self.assertIsNone(rating["score"])

    def test_preferred_queue_only_wins_when_it_has_enough_games(self):
        matches = [make_match(i) for i in range(6)]
        matches += [make_match(i, queue=450) for i in range(6, 11)]
        self.assertEqual(rate_recent_matches(matches, "player", 450)["queue_id"], 450)
        self.assertEqual(rate_recent_matches(matches[:-1], "player", 450)["queue_id"], 420)

    def test_support_uses_vision_and_missing_role_data_is_omitted(self):
        rated = rate_recent_matches([make_match(i, support=True) for i in range(5)], "player")
        position = rated["details"][2]
        self.assertIn("辅助视野分", position["text"])
        self.assertEqual(position["weight"], 20)
        rated = rate_recent_matches([make_match(i) for i in range(5)], "player")
        self.assertIsNone(rated["details"][2]["score"])
        self.assertAlmostEqual(sum(row["weight"] for row in rated["details"]), 100)

    def test_outcomes_can_change_total_by_only_ten_points(self):
        wins = rate_recent_matches([make_match(i) for i in range(5)], "player")
        losses = rate_recent_matches([make_match(i, win=False) for i in range(5)], "player")
        self.assertAlmostEqual(wins["score"] - losses["score"], 10)

    def test_skips_duplicates_remakes_and_training(self):
        matches = [make_match(i) for i in range(1, 5)]
        matches += [make_match(1), make_match(5, duration=250), make_match(6, queue=3140)]
        self.assertEqual(rate_recent_matches(matches, "player")["sample_count"], 4)


if __name__ == "__main__":
    unittest.main()
