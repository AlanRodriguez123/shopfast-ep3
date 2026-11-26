"""Script Locust para pruebas de carga del Integrante 03."""

import os
import random
import uuid

from locust import HttpUser, between, task


TOKEN = os.getenv("API_AUTH_TOKEN", "shopfast-ep3-local-dev-token")


class ShopFastUser(HttpUser):
    wait_time = between(0.05, 0.2)

    def on_start(self):
        self.headers = {"Authorization": f"Bearer {TOKEN}"}

    @task(4)
    def get_recommendations(self):
        user = random.choice(["U166", "U7", "U8", None])
        ctx = random.choice(["movil", "audio", "video", "redes"])
        self.client.post(
            "/v1/recommendations",
            headers=self.headers,
            json={"usuario": user, "contexto": ctx, "superficie": "inicio", "limite": 10},
            name="/v1/recommendations",
        )

    @task(2)
    def post_event(self):
        self.client.post(
            "/v1/events",
            headers=self.headers,
            json={
                "fuente": "web",
                "id": f"load-{uuid.uuid4().hex[:10]}",
                "tipo": "impresion",
                "producto": f"P{random.randint(1, 80)}",
                "usuario": "U166",
            },
            name="/v1/events",
        )
