from __future__ import annotations

import json
import os
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient

from app import create_app
from run_daily import export_latest_picks
from src.data_models import Prediction


def test_run_daily_export_writes_local_file_when_api_not_configured(tmp_path) -> None:
    """Falls back to writing a local file when PICKS_API_URL / PICKS_UPDATE_SECRET are absent."""
    output_path = tmp_path / "latest_picks.json"
    now = datetime.now(UTC)

    with patch.dict(os.environ, {}, clear=False):
        os.environ.pop("PICKS_API_URL", None)
        os.environ.pop("PICKS_UPDATE_SECRET", None)

        payload = export_latest_picks(
            [
                _prediction(now + timedelta(hours=3), expected_value=0.042),
                _prediction(now + timedelta(hours=4), expected_value=-0.01),
                _prediction(now - timedelta(minutes=5), expected_value=0.05),
            ],
            output_path=output_path,
            now=now,
        )

    assert output_path.exists()
    saved = json.loads(output_path.read_text(encoding="utf-8"))
    assert saved == payload
    assert len(saved["picks"]) == 1
    assert saved["picks"][0] == {
        "match": "Team A vs Team B",
        "bet_type": "Over 2.5",
        "pick": "Over 2.5",
        "odds": 1.95,
        "ev": "+4.2%",
    }


def test_run_daily_export_posts_to_api_when_configured(tmp_path) -> None:
    """POSTs picks to the API when PICKS_API_URL and PICKS_UPDATE_SECRET are set."""
    output_path = tmp_path / "latest_picks.json"
    now = datetime.now(UTC)

    mock_response = MagicMock()
    mock_response.raise_for_status = MagicMock()

    with patch.dict(
        os.environ,
        {"PICKS_API_URL": "https://example.railway.internal/api/update-picks", "PICKS_UPDATE_SECRET": "test-secret"},
    ):
        with patch("httpx.Client") as mock_client_cls:
            mock_client = MagicMock()
            mock_client_cls.return_value.__enter__ = MagicMock(return_value=mock_client)
            mock_client_cls.return_value.__exit__ = MagicMock(return_value=False)
            mock_client.post.return_value = mock_response

            payload = export_latest_picks(
                [_prediction(now + timedelta(hours=3), expected_value=0.042)],
                output_path=output_path,
                now=now,
            )

    # Should have POSTed to the API
    mock_client.post.assert_called_once()
    call_kwargs = mock_client.post.call_args
    assert call_kwargs[0][0] == "https://example.railway.internal/api/update-picks"
    assert call_kwargs[1]["headers"]["Authorization"] == "Bearer test-secret"
    assert call_kwargs[1]["json"] == payload

    # Should NOT have written a local file
    assert not output_path.exists()


def test_api_picks_returns_file_contents(tmp_path) -> None:
    picks_path = tmp_path / "latest_picks.json"
    picks_path.write_text(
        json.dumps(
            {
                "last_updated": "2026-04-27T08:00:00+00:00",
                "picks": [{"match": "A vs B", "bet_type": "BTTS", "pick": "Yes", "odds": 1.8, "ev": "+2.1%"}],
            }
        ),
        encoding="utf-8",
    )

    client = TestClient(create_app(picks_path=picks_path))
    response = client.get("/api/picks")

    assert response.status_code == 200
    assert response.json()["picks"][0]["match"] == "A vs B"


def test_api_picks_returns_empty_list_when_file_missing(tmp_path) -> None:
    client = TestClient(create_app(picks_path=tmp_path / "missing.json"))
    response = client.get("/api/picks")

    assert response.status_code == 200
    assert response.json() == {"last_updated": None, "picks": []}


# ---------------------------------------------------------------------------
# POST /api/update-picks tests
# ---------------------------------------------------------------------------

_VALID_PAYLOAD = {
    "last_updated": "2026-04-27T08:00:00+00:00",
    "picks": [{"match": "A vs B", "bet_type": "BTTS", "pick": "Yes", "odds": 1.8, "ev": "+2.1%"}],
}


def test_update_picks_writes_file_and_returns_success(tmp_path) -> None:
    picks_path = tmp_path / "latest_picks.json"
    client = TestClient(create_app(picks_path=picks_path))

    with patch.dict(os.environ, {"PICKS_UPDATE_SECRET": "my-secret"}):
        response = client.post(
            "/api/update-picks",
            json=_VALID_PAYLOAD,
            headers={"Authorization": "Bearer my-secret"},
        )

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "success"
    assert "1 picks" in body["message"]

    saved = json.loads(picks_path.read_text(encoding="utf-8"))
    assert saved == _VALID_PAYLOAD


def test_update_picks_returns_401_with_wrong_token(tmp_path) -> None:
    client = TestClient(create_app(picks_path=tmp_path / "picks.json"))

    with patch.dict(os.environ, {"PICKS_UPDATE_SECRET": "correct-secret"}):
        response = client.post(
            "/api/update-picks",
            json=_VALID_PAYLOAD,
            headers={"Authorization": "Bearer wrong-secret"},
        )

    assert response.status_code == 401


def test_update_picks_returns_401_with_missing_token(tmp_path) -> None:
    client = TestClient(create_app(picks_path=tmp_path / "picks.json"))

    with patch.dict(os.environ, {"PICKS_UPDATE_SECRET": "correct-secret"}):
        response = client.post("/api/update-picks", json=_VALID_PAYLOAD)

    assert response.status_code == 401


def test_update_picks_returns_500_when_secret_not_configured(tmp_path) -> None:
    client = TestClient(create_app(picks_path=tmp_path / "picks.json"))

    with patch.dict(os.environ, {}, clear=False):
        os.environ.pop("PICKS_UPDATE_SECRET", None)
        response = client.post(
            "/api/update-picks",
            json=_VALID_PAYLOAD,
            headers={"Authorization": "Bearer any-token"},
        )

    assert response.status_code == 500


def test_update_picks_returns_400_with_invalid_payload(tmp_path) -> None:
    client = TestClient(create_app(picks_path=tmp_path / "picks.json"))

    with patch.dict(os.environ, {"PICKS_UPDATE_SECRET": "my-secret"}):
        response = client.post(
            "/api/update-picks",
            json={"unexpected": "structure"},
            headers={"Authorization": "Bearer my-secret"},
        )

    assert response.status_code == 400


def test_get_picks_reflects_posted_data(tmp_path) -> None:
    """End-to-end: POST picks then GET picks returns the same data."""
    picks_path = tmp_path / "latest_picks.json"
    client = TestClient(create_app(picks_path=picks_path))

    with patch.dict(os.environ, {"PICKS_UPDATE_SECRET": "my-secret"}):
        post_resp = client.post(
            "/api/update-picks",
            json=_VALID_PAYLOAD,
            headers={"Authorization": "Bearer my-secret"},
        )
    assert post_resp.status_code == 200

    get_resp = client.get("/api/picks")
    assert get_resp.status_code == 200
    assert get_resp.json() == _VALID_PAYLOAD


def _prediction(kickoff: datetime, expected_value: float) -> Prediction:
    return Prediction(
        kickoff_time=kickoff,
        league="Example League",
        country="Example",
        data_source="footystats",
        match_id="real-1",
        market_id="ou25",
        selection_id="over25",
        match="Team A vs Team B",
        market="Over/Under 2.5",
        selection="Over 2.5",
        bet_on="Over 2.5",
        odds=1.95,
        model_probability=0.54,
        raw_implied_probability=0.5128,
        normalized_implied_probability=0.50,
        edge=0.04,
        expected_value=expected_value,
        confidence_score=0.72,
        data_quality_score=0.86,
        recommended_stake_pct=0.5,
        recommended_stake_amount=50.0,
        recommendation_type="main",
        risk_tier="medium",
        reason_codes=["Over 2.5 model 54% vs implied 50%"],
    )
