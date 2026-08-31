# Immutable release artifacts

ReportFlow 的 Kubernetes base 故意使用下面这个不可拉取的镜像：

```text
reportflow.invalid/reportflow@sha256:0000000000000000000000000000000000000000000000000000000000000000
```

直接部署 base 应当失败，而不是悄悄使用某个本地缓存或后来被覆盖的 tag。生产发布必须先把目标 registry 的不可变 manifest digest、对该 digest 生成的 CycloneDX SBOM、源码 revision、应用 schema head 和最终 Kubernetes 文件绑定到 Ed25519 签名发布包。

## 信任边界

签名发布包能够发现以下问题：

- tag 被覆盖，或 API、Worker、migration、preflight 使用了不同镜像；
- SBOM、Kubernetes YAML、source revision、schema revision 或签名字段被修改；
- 发布目录出现未纳入签名的额外文件、符号链接或缺失文件；
- 使用错误公钥、错误 Key ID、旧 checkout 或错误的目标镜像进行部署。

它不替代 registry 原生签名、透明日志或 admission policy。发布流水线必须先推送镜像，取得 registry 返回的 manifest digest，然后以这个精确的 `registry/repository@sha256:...` 作为扫描、签名、发布包和部署的共同 subject。不能把本地 Docker image ID 当作 registry manifest digest。

## 生成

发布私钥必须来自 Secret Manager，使用独立于备份签名的用途和 Key ID，只挂载到发布 Job，权限为 `0400` 或 `0600`。下面的变量只是示意：

```bash
IMAGE='registry.example.com/reportflow/reportflow@sha256:<registry-manifest-digest>'
SOURCE_REVISION='<full-40-or-64-character-source-revision>'

# 必须扫描上面的精确 digest，而不是 tag。
trivy image --format cyclonedx --output reportflow-sbom.cdx.json "$IMAGE"

python scripts/release_bundle.py create \
  --image "$IMAGE" \
  --sbom ./reportflow-sbom.cdx.json \
  --source-revision "$SOURCE_REVISION" \
  --output ./reportflow-release \
  --private-key-file /run/secrets/reportflow-release-private.pem \
  --key-id release-2026-q3
```

工具拒绝可变 tag、无显式 registry、占位镜像、短 source revision、非 CycloneDX SBOM、权限过宽或符号链接私钥，以及覆盖已有输出。输出目录中包含：

- `release.bundle.json`：Ed25519 签名信任根；
- `evidence/reportflow-sbom.cdx.json`：签名绑定的 SBOM；
- `manifests/`：全部部署文件。四个工作负载使用同一个 digest；Job 名带 source revision 前缀，避免覆盖旧 Job；Deployment 和 Pod template 都带 image digest、source revision、release Key ID 注解。发布包生成与验签同时要求 migration 只引用 `reportflow-migration`，API/Worker/preflight 只引用 `reportflow-runtime`，并要求 migration 执行授权重放入口。

## 独立验证

验证端只挂载受审公钥，并且必须从发布审批记录独立取得 expected image、source revision 和 Key ID，不能只相信 bundle 自己声明的值：

```bash
python scripts/release_bundle.py verify \
  --release-root ./reportflow-release \
  --expected-image "$IMAGE" \
  --expected-source-revision "$SOURCE_REVISION" \
  --expected-schema-revision 0011_idempotency_digest \
  --public-key-file /etc/reportflow/trust/release-public.pem \
  --expected-key-id release-2026-q3
```

只有输出 `RELEASE_BUNDLE_VERIFY_OK` 才能继续。验证应在上传制品后、部署前各执行一次；发布包、公钥指纹、registry 签名/透明日志证据和审批单应按审计保留期一起保存。

## 部署顺序

生成目录中的 `kustomization.yaml` 只包含长期运行资源，不自动运行一次性 Job。推荐顺序：

```bash
kubectl apply -f reportflow-release/manifests/configmap.yaml
kubectl apply -f reportflow-release/manifests/network-policy.yaml
kubectl apply -f reportflow-release/manifests/migration-job.yaml
kubectl wait --for=condition=complete --timeout=10m \
  job/reportflow-migrate-${SOURCE_REVISION:0:12}

kubectl apply -f reportflow-release/manifests/preflight-job.yaml
kubectl wait --for=condition=complete --timeout=5m \
  job/reportflow-preflight-${SOURCE_REVISION:0:12}

kubectl apply -k reportflow-release/manifests
kubectl rollout status deployment/reportflow-api
kubectl rollout status deployment/reportflow-worker
```

流量只应在 migration、preflight 和 rollout 全部成功，并再次核对运行中 Pod 的 `imageID` 与已批准 digest 后开放。失败时保留发布目录和 Job 日志；不要修改签名包或把占位镜像换回 tag 来绕过门槛。

