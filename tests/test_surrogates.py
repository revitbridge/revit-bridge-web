def test_invalid_designer_unicode_returns_safe_422(client, device):
    response = client.post("/api/chat", headers={**device[0], "Content-Type": "application/json"},
                           content=b'{"message":"\\ud800"}')
    assert response.status_code == 422 and response.json() == {"error": "invalid_args"}
