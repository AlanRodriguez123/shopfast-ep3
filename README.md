# ShopFast — Evaluación Parcial 3

Proyecto grupal desarrollado para la asignatura Arquitectura de Sistemas de IA (ITY1102).

## Descripción

ShopFast corresponde a un prototipo de sistema de recomendación personalizada para comercio electrónico, orientado a mejorar la experiencia del cliente y evaluar la viabilidad técnica, operacional y comercial de su implementación.

La solución integra un modelo de regresión logística desarrollado con scikit-learn, una API REST mediante FastAPI, procesamiento asíncrono de eventos con RabbitMQ, persistencia en SQLite y un dashboard de monitoreo operacional.

## Componentes del proyecto

- **Parte 1:** análisis comercial, entrenamiento, evaluación y exportación del modelo de IA.
- **Parte 2:** arquitectura distribuida, implementación e integración de servicios.
- **Parte 3:** validación funcional, rendimiento, dimensionamiento, costos y continuidad operacional.

## Tecnologías utilizadas

Python, Google Colab, scikit-learn, FastAPI, RabbitMQ, SQLite, Docker Compose, Pytest, Locust y ngrok.

## Acceso al prototipo

- [Dashboard ShopFast](https://dispute-challenge-hardness.ngrok-free.dev/)
- [Documentación de la API — Swagger](https://dispute-challenge-hardness.ngrok-free.dev/docs)

El prototipo se ejecuta localmente y se expone mediante un túnel HTTPS. Esta alternativa se adoptó debido a las restricciones de permisos encontradas en AWS, por lo que el despliegue en SageMaker permanece pendiente.

## Principales resultados

- NDCG@10 del modelo candidato: 0,6468.
- Mejora relativa de NDCG@10 respecto al baseline: 58,35%.
- Recall del modelo candidato: 92,22%.
- Rendimiento local promedio: 38,09 solicitudes de recomendación por segundo.
- Latencia p95: 330 ms.
- Segundo ensayo de carga: 49.954 solicitudes sin fallos registrados.

## Integrantes

- Alexander Lambie
- Alan Rodriguez
- Greg Astete

## Documentación

Las instrucciones detalladas de instalación y ejecución se encuentran en el README de la carpeta de implementación. El repositorio reúne el código fuente, datasets, modelos, análisis y evidencias correspondientes a la evaluación.