
import pandas as pd
import joblib


def cargar_modelo(ruta="shopfast_modelo.joblib"):

    return joblib.load(ruta)


def puntuar_candidatos(datos, artefacto, modo="candidato"):

    datos = datos.copy()

    if modo == "candidato":

        # Construcción de características predictivas
        datos["usuario_categoria"] = (
            datos["usuario"].fillna("anonimo").astype(str) +
            "_" +
            datos["categoria"].astype(str)
        )

        datos["coincide_categoria"] = (
            datos["contexto"] == datos["categoria"]
        ).astype(int)

        # Selección de características
        X = datos[artefacto["caracteristicas"]]

        # Inferencia
        datos["score"] = (
            artefacto["modelo"].predict_proba(X)[:, 1]
        )

    elif modo == "baseline":

        datos["score"] = (
            datos["producto"]
            .map(artefacto["baseline_scores"])
            .fillna(artefacto["ctr_global"])
        )

    else:
        raise ValueError("Modo de inferencia no válido.")

    return datos[["producto", "score"]].copy()
