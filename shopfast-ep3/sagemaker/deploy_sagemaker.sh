#!/usr/bin/env bash
# =============================================================================
# deploy_sagemaker.sh – ShopFast EP3
# Sube el contenedor de inferencia a Amazon ECR y crea el Endpoint SageMaker.
#
# Requisitos previos:
#   1. AWS CLI configurado (perfil con rol autorizado o credenciales temporales).
#   2. Docker Desktop activo.
#   3. Variables de entorno definidas (ver sección CONFIGURACIÓN).
#
# Uso:
#   chmod +x sagemaker/deploy_sagemaker.sh
#   ./sagemaker/deploy_sagemaker.sh
#
# Para solo construir y subir la imagen (sin crear el endpoint):
#   ONLY_PUSH=true ./sagemaker/deploy_sagemaker.sh
# =============================================================================

set -euo pipefail

# ---------------------------------------------------------------------------
# CONFIGURACIÓN – ajustar antes de ejecutar
# ---------------------------------------------------------------------------
AWS_REGION="${AWS_REGION:-us-east-1}"
AWS_ACCOUNT_ID="${AWS_ACCOUNT_ID:-}"          # Se auto-detecta si está vacío
ECR_REPO_NAME="${ECR_REPO_NAME:-shopfast-ep3-inference}"
IMAGE_TAG="${IMAGE_TAG:-latest}"
SAGEMAKER_ROLE_ARN="${SAGEMAKER_ROLE_ARN:-}"  # arn:aws:iam::<ACCOUNT>:role/<ROLE>
ENDPOINT_NAME="${ENDPOINT_NAME:-shopfast-ep3-endpoint}"
ENDPOINT_CONFIG_NAME="${ENDPOINT_CONFIG_NAME:-shopfast-ep3-config}"
INSTANCE_TYPE="${INSTANCE_TYPE:-ml.t2.medium}"  # o ml.m5.large según cuota
MODEL_DATA_S3="${MODEL_DATA_S3:-}"              # s3://<bucket>/model.tar.gz (ver paso 2)
ONLY_PUSH="${ONLY_PUSH:-false}"

# ---------------------------------------------------------------------------
# 0. Auto-detectar Account ID si no se proporcionó
# ---------------------------------------------------------------------------
if [[ -z "$AWS_ACCOUNT_ID" ]]; then
  echo "[0] Auto-detectando AWS Account ID..."
  AWS_ACCOUNT_ID=$(aws sts get-caller-identity --query Account --output text)
fi
ECR_REGISTRY="${AWS_ACCOUNT_ID}.dkr.ecr.${AWS_REGION}.amazonaws.com"
FULL_IMAGE="${ECR_REGISTRY}/${ECR_REPO_NAME}:${IMAGE_TAG}"
echo "[INFO] Región: $AWS_REGION | Cuenta: $AWS_ACCOUNT_ID | Imagen: $FULL_IMAGE"

# ---------------------------------------------------------------------------
# 1. Crear repositorio ECR si no existe
# ---------------------------------------------------------------------------
echo "[1] Verificando/creando repositorio ECR '$ECR_REPO_NAME'..."
aws ecr describe-repositories \
    --repository-names "$ECR_REPO_NAME" \
    --region "$AWS_REGION" \
    --query "repositories[0].repositoryUri" \
    --output text 2>/dev/null \
  || aws ecr create-repository \
       --repository-name "$ECR_REPO_NAME" \
       --region "$AWS_REGION" \
       --image-scanning-configuration scanOnPush=true \
       --query "repository.repositoryUri" \
       --output text
echo "    ECR OK"

# ---------------------------------------------------------------------------
# 2. Subir artefacto del modelo a S3 (si MODEL_DATA_S3 no está definido)
#    El modelo se empaqueta como model.tar.gz con la estructura:
#      shopfast_modelo.joblib
#      inferencia_shopfast.py
#      catalogo_shopfast.csv
# ---------------------------------------------------------------------------
if [[ -z "$MODEL_DATA_S3" ]]; then
  S3_BUCKET="${S3_BUCKET:-shopfast-ep3-models-${AWS_ACCOUNT_ID}}"
  echo "[2] Subiendo artefactos a s3://$S3_BUCKET/ep3/model.tar.gz ..."

  # Crear bucket si no existe (ignora error si ya existe en la misma cuenta)
  aws s3api create-bucket \
      --bucket "$S3_BUCKET" \
      --region "$AWS_REGION" \
      $([ "$AWS_REGION" != "us-east-1" ] && echo "--create-bucket-configuration LocationConstraint=$AWS_REGION") \
      2>/dev/null || true
  aws s3api put-bucket-versioning \
      --bucket "$S3_BUCKET" \
      --versioning-configuration Status=Enabled 2>/dev/null || true

  TMP_DIR=$(mktemp -d)
  cp models/shopfast_modelo.joblib "$TMP_DIR/"
  cp models/inferencia_shopfast.py "$TMP_DIR/"
  cp models/catalogo_shopfast.csv  "$TMP_DIR/"
  tar -czf "${TMP_DIR}/model.tar.gz" -C "$TMP_DIR" \
      shopfast_modelo.joblib inferencia_shopfast.py catalogo_shopfast.csv

  aws s3 cp "${TMP_DIR}/model.tar.gz" "s3://${S3_BUCKET}/ep3/model.tar.gz" \
      --region "$AWS_REGION"
  rm -rf "$TMP_DIR"
  MODEL_DATA_S3="s3://${S3_BUCKET}/ep3/model.tar.gz"
  echo "    Artefacto subido: $MODEL_DATA_S3"
else
  echo "[2] Usando artefacto existente: $MODEL_DATA_S3"
fi

# ---------------------------------------------------------------------------
# 3. Construir imagen Docker y hacer push a ECR
# ---------------------------------------------------------------------------
echo "[3] Autenticando Docker con ECR..."
aws ecr get-login-password --region "$AWS_REGION" |
    docker login --username AWS --password-stdin "$ECR_REGISTRY"

echo "[3] Construyendo imagen compatible con SageMaker..."
docker buildx build \
    --platform linux/amd64 \
    --provenance=false \
    --sbom=false \
    -f sagemaker/Dockerfile.sagemaker \
    --output "type=image,name=$FULL_IMAGE,push=true,oci-mediatypes=false" \
    .

MEDIA_TYPE=$(aws ecr batch-get-image \
    --repository-name "$ECR_REPO_NAME" \
    --image-ids imageTag="$IMAGE_TAG" \
    --region "$AWS_REGION" \
    --query 'images[0].imageManifestMediaType' \
    --output text)

echo "Formato publicado: $MEDIA_TYPE"

if [[ "$MEDIA_TYPE" != "application/vnd.docker.distribution.manifest.v2+json" ]]; then
    echo "ERROR: Formato incompatible con SageMaker."
    exit 1
fi

if [[ "$ONLY_PUSH" == "true" ]]; then
  echo "[INFO] ONLY_PUSH=true → deteniendo antes de crear el endpoint."
  exit 0
fi

# ---------------------------------------------------------------------------
# 4. Registrar el modelo en SageMaker
# ---------------------------------------------------------------------------
if [[ -z "$SAGEMAKER_ROLE_ARN" ]]; then
  echo "[ERROR] Debes definir SAGEMAKER_ROLE_ARN antes de crear el Endpoint."
  echo "  Ejemplo: export SAGEMAKER_ROLE_ARN=arn:aws:iam::${AWS_ACCOUNT_ID}:role/SageMakerExecutionRole"
  exit 1
fi

SM_MODEL_NAME="shopfast-ep3-model-$(date +%Y%m%d%H%M)"
echo "[4] Registrando modelo SageMaker '$SM_MODEL_NAME'..."
aws sagemaker create-model \
    --model-name "$SM_MODEL_NAME" \
    --primary-container \
        Image="$FULL_IMAGE",ModelDataUrl="$MODEL_DATA_S3",Environment="{MODEL_DIR=/opt/ml/model}" \
    --execution-role-arn "$SAGEMAKER_ROLE_ARN" \
    --region "$AWS_REGION" \
    --query "ModelArn" \
    --output text
echo "    Modelo registrado."

# ---------------------------------------------------------------------------
# 5. Crear la configuración del Endpoint
# ---------------------------------------------------------------------------
echo "[5] Creando EndpointConfig '$ENDPOINT_CONFIG_NAME'..."
aws sagemaker create-endpoint-config \
    --endpoint-config-name "$ENDPOINT_CONFIG_NAME" \
    --production-variants \
        "VariantName=AllTraffic,ModelName=${SM_MODEL_NAME},InstanceType=${INSTANCE_TYPE},InitialInstanceCount=1,InitialVariantWeight=1" \
    --region "$AWS_REGION" \
    --query "EndpointConfigArn" \
    --output text
echo "    EndpointConfig creado."

# ---------------------------------------------------------------------------
# 6. Crear o actualizar el Endpoint
# ---------------------------------------------------------------------------
ENDPOINT_EXISTS=$(aws sagemaker describe-endpoint \
    --endpoint-name "$ENDPOINT_NAME" \
    --region "$AWS_REGION" \
    --query "EndpointStatus" \
    --output text 2>/dev/null || echo "NOTFOUND")

if [[ "$ENDPOINT_EXISTS" == "NOTFOUND" ]]; then
  echo "[6] Creando Endpoint '$ENDPOINT_NAME' (esto puede tomar ~5 min)..."
  aws sagemaker create-endpoint \
      --endpoint-name "$ENDPOINT_NAME" \
      --endpoint-config-name "$ENDPOINT_CONFIG_NAME" \
      --region "$AWS_REGION"
else
  echo "[6] Actualizando Endpoint existente '$ENDPOINT_NAME'..."
  aws sagemaker update-endpoint \
      --endpoint-name "$ENDPOINT_NAME" \
      --endpoint-config-name "$ENDPOINT_CONFIG_NAME" \
      --region "$AWS_REGION"
fi

echo "[6] Esperando a que el Endpoint esté InService..."
aws sagemaker wait endpoint-in-service \
    --endpoint-name "$ENDPOINT_NAME" \
    --region "$AWS_REGION"

echo ""
echo "✅  Endpoint listo: $ENDPOINT_NAME"
echo ""
echo "Próximos pasos:"
echo "  1. Agrega en tu .env de EC2:"
echo "       INFERENCE_BACKEND=sagemaker"
echo "       SAGEMAKER_ENDPOINT_NAME=$ENDPOINT_NAME"
echo "       AWS_REGION=$AWS_REGION"
echo "       CLOUDWATCH_ENABLED=true"
echo "  2. docker compose up --build -d"
echo "  3. Verifica en GET /health → 'sagemaker_endpoint_configurado: true'"
