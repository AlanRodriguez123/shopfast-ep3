
SHOPFAST - MODELO DE RECOMENDACION
=================================

Version: shopfast-lr-1.0
Algoritmo: Logistic Regression
Hiperparametro C: 0.1
Python: 3.13.16

INSTALACION
-----------
pip install -r requirements_modelo.txt

UTILIZACION
-----------
Importar cargar_modelo y puntuar_candidatos
desde inferencia_shopfast.py.

Cargar shopfast_modelo.joblib mediante cargar_modelo().

Proporcionar un DataFrame con las columnas:
usuario, contexto, producto, categoria, precio_usd.

El usuario puede ser nulo.
Los identificadores de producto deben ser strings.

El modo candidato utiliza el modelo de Machine Learning.
El modo baseline utiliza la popularidad historica.

La funcion devuelve producto y score.

Ordenar por score descendente y producto ascendente
en caso de empate.

Aplicar las reglas de inventario, vigencia y elegibilidad
antes de seleccionar un maximo de diez recomendaciones.

El modelo no valida inventario ni garantiza disponibilidad.

Los archivos de ejemplo permiten comprobar la inferencia.

Cargar solamente artefactos Joblib de origen confiable.
