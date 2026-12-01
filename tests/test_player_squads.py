import unittest
from unittest.mock import patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from database import models
from services import player_service
from services.api_football import ApiFootballClient


class PlayerSquadTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite:///:memory:")
        models.Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine)
        self.session = self.Session()

    def tearDown(self):
        self.session.close()
        self.engine.dispose()

    def test_squad_endpoint_uses_team_parameter(self):
        client = ApiFootballClient(api_key="test-key")
        with patch.object(client, "_get", return_value={"response": []}) as get:
            result = client.get_squads(85)
        self.assertEqual(result, {"response": []})
        get.assert_called_once_with("/players/squads", {"team": 85})

    def test_refresh_replaces_active_roster_and_keeps_old_statistics(self):
        self.session.add(models.Player(id=1, name="Ancien joueur"))
        self.session.add(
            models.PlayerStatistic(
                player_id=1,
                league_id=61,
                season=2026,
                team_id=85,
                team_name="Ancien club",
                goals_total=8,
            )
        )
        self.session.add(
            models.TeamSquad(
                league_id=61,
                season=2026,
                team_id=85,
                player_id=1,
            )
        )
        self.session.commit()

        api_response = {
            "response": [
                {
                    "team": {"id": 85, "name": "Nouveau club", "logo": "club.png"},
                    "players": [
                        {"id": 2, "name": "Joueur arrivé", "age": 24, "photo": "2.png"},
                        {"id": 3, "name": "Jeune joueur", "age": 19, "photo": "3.png"},
                    ],
                }
            ]
        }
        with patch.object(player_service.client, "get_squads", return_value=api_response):
            count = player_service._sync_team_squad(
                self.session, league_id=61, season=2026, team_id=85
            )

        active_ids = {
            row.player_id
            for row in self.session.query(models.TeamSquad).filter_by(
                league_id=61, season=2026, team_id=85
            )
        }
        old_statistics = self.session.get(
            models.PlayerStatistic, (1, 61, 2026, 85)
        )
        new_statistics = self.session.get(
            models.PlayerStatistic, (2, 61, 2026, 85)
        )

        self.assertEqual(count, 2)
        self.assertEqual(active_ids, {2, 3})
        self.assertEqual(old_statistics.goals_total, 8)
        self.assertEqual(old_statistics.team_name, "Ancien club")
        self.assertIsNotNone(new_statistics)
        self.assertIsNone(new_statistics.goals_total)


    def test_empty_roster_does_not_clear_saved_roster(self):
        self.session.add(models.Player(id=1, name="Joueur conservé"))
        self.session.add(
            models.TeamSquad(
                league_id=61,
                season=2026,
                team_id=85,
                player_id=1,
            )
        )
        self.session.commit()

        api_response = {
            "response": [
                {"team": {"id": 85, "name": "Club"}, "players": []}
            ]
        }
        with patch.object(player_service.client, "get_squads", return_value=api_response):
            with self.assertRaisesRegex(RuntimeError, "Aucun identifiant joueur valide"):
                player_service._sync_team_squad(
                    self.session, league_id=61, season=2026, team_id=85
                )

        active_ids = {
            row.player_id
            for row in self.session.query(models.TeamSquad).filter_by(
                league_id=61, season=2026, team_id=85
            )
        }
        self.assertEqual(active_ids, {1})

    def test_invalid_squad_response_does_not_clear_saved_roster(self):
        self.session.add(models.Player(id=1, name="Joueur conservé"))
        self.session.add(
            models.TeamSquad(
                league_id=61,
                season=2026,
                team_id=85,
                player_id=1,
            )
        )
        self.session.commit()

        with patch.object(
            player_service.client, "get_squads", return_value={"response": []}
        ):
            with self.assertRaisesRegex(RuntimeError, "effectif enregistré est conservé"):
                player_service._sync_team_squad(
                    self.session, league_id=61, season=2026, team_id=85
                )

        active_ids = {
            row.player_id
            for row in self.session.query(models.TeamSquad).filter_by(
                league_id=61, season=2026, team_id=85
            )
        }
        self.assertEqual(active_ids, {1})


if __name__ == "__main__":
    unittest.main()
