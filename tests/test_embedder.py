import pytest
from fastapi.testclient import TestClient

from zeroclaw.embedder.server import create_app

MODEL_NAME = "test-model"


def stub_embed(texts: list[str]) -> list[list[float]]:
    assert texts, "the server must not call the embedder with an empty batch"
    return [[0.1, 0.2, 0.3] for _ in texts]


def test_embed_accepts_string_input():
    c = TestClient(create_app(MODEL_NAME, stub_embed))
    r = c.post("/v1/embeddings", json={"model": MODEL_NAME, "input": "hello"})
    assert r.status_code == 200
    assert r.json() == {
        "object": "list",
        "data": [{"object": "embedding", "index": 0, "embedding": [0.1, 0.2, 0.3]}],
        "model": MODEL_NAME,
    }


def test_embed_accepts_list_input_in_order():
    c = TestClient(create_app(MODEL_NAME, stub_embed))
    r = c.post("/v1/embeddings", json={"model": MODEL_NAME, "input": ["a", "b"]})
    assert r.status_code == 200
    assert [d["index"] for d in r.json()["data"]] == [0, 1]
    assert [d["embedding"] for d in r.json()["data"]] == [[0.1, 0.2, 0.3]] * 2


def test_embed_empty_input_list_returns_empty_data():
    c = TestClient(create_app(MODEL_NAME, stub_embed))  # stub raises if called with []
    r = c.post("/v1/embeddings", json={"model": MODEL_NAME, "input": []})
    assert r.status_code == 200
    assert r.json()["data"] == []


def test_embed_rejects_unknown_model():
    c = TestClient(create_app(MODEL_NAME, stub_embed))
    r = c.post("/v1/embeddings", json={"model": "not-the-model", "input": "hi"})
    assert r.status_code == 400


@pytest.mark.parametrize("bad", [5, [1], None])
def test_embed_rejects_bad_input_type(bad):
    c = TestClient(create_app(MODEL_NAME, stub_embed))
    r = c.post("/v1/embeddings", json={"model": MODEL_NAME, "input": bad})
    assert r.status_code == 400


def test_health():
    assert (
        TestClient(create_app(MODEL_NAME, stub_embed)).get("/health").status_code == 200
    )
