from datetime import UTC, datetime, timedelta

import pytest


def create_auction(client, title):
    start = datetime.now(UTC)
    response = client.post(
        "/api/v1/auctions",
        json={
            "title": title,
            "starts_at": start.isoformat(),
            "ends_at": (start + timedelta(hours=1)).isoformat(),
        },
    )
    assert response.status_code == 201
    return response.json()


def test_list_requires_operator(raw_client):
    assert raw_client.get("/api/v1/auctions").status_code == 401


def test_list_filters_status_and_paginates(client):
    first = create_auction(client, "First auction")
    second = create_auction(client, "Second auction")
    seller = client.post(
        "/api/v1/sellers", json={"name": "Seller", "email": "list@example.com"}
    )
    assert seller.status_code == 201
    assert (
        client.post(
            f"/api/v1/auctions/{first['id']}/lots",
            json={
                "seller_id": seller.json()["id"],
                "title": "List test lot",
                "starting_price": "10.00",
            },
        ).status_code
        == 201
    )
    assert client.post(f"/api/v1/auctions/{first['id']}/open").status_code == 200
    assert client.post(f"/api/v1/auctions/{first['id']}/close").status_code == 200
    page = client.get("/api/v1/auctions?limit=1&offset=0").json()
    assert page["total"] == 2 and page["limit"] == 1 and page["offset"] == 0
    assert [row["id"] for row in page["items"]] == [second["id"]]
    next_page = client.get("/api/v1/auctions?limit=1&offset=1").json()
    assert [row["id"] for row in next_page["items"]] == [first["id"]]
    closed = client.get("/api/v1/auctions?status=CLOSED").json()
    assert closed["total"] == 1 and closed["items"][0]["id"] == first["id"]
    draft = client.get("/api/v1/auctions?status=DRAFT").json()
    assert draft["total"] == 1 and draft["items"][0]["id"] == second["id"]
    assert client.get("/api/v1/auctions?status=OPEN").json()["items"] == []
    assert client.get("/api/v1/auctions?offset=100").json()["items"] == []


@pytest.mark.parametrize(
    "query",
    ["status=UNKNOWN", "limit=0", "limit=101", "offset=-1", "status=%27%20OR%201=1"],
)
def test_list_rejects_invalid_filters(client, query):
    assert client.get("/api/v1/auctions?" + query).status_code == 422


def test_list_empty_and_ui_controls(client):
    assert client.get("/api/v1/auctions").json() == {
        "items": [],
        "total": 0,
        "limit": 20,
        "offset": 0,
    }
    html = client.get("/").text
    assert 'id="auction-list-form"' in html
    assert "Найти аукционы" in html
