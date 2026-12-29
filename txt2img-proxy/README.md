# txt2img-proxy — 文生图 API 网关（多提供商通用版）

一个薄 API 网关，让你在 **RK3588 (ARM64) K8s 集群** 里，通过统一的 API 接口调多家的文生图服务。

```
你的服务 →  txt2img-proxy (集群内)  →  火山引擎 / Replicate / Together / OpenAI / Stability
  (调用方)     统一 API 网关           (按 PROVIDER 切换)
```

- ✅ **原生 ARM64** — 纯 Python 容器，无需 GPU 驱动
- ✅ **多提供商** — 切换 `PROVIDER` 环境变量即可
- ✅ **统一接口** — `/generate` 传入 prompt，返回 base64
- ✅ **低资源消耗** — 128MiB 起步

## 可选的本地 GPU 生图、编辑与图片处理

启用后，页面顶部可把提示词和一张可选的参考 PNG 发往 Windows 显卡。点击「提交到本地显卡」即返回任务编号，保存编号就能在刷新页面后继续「查询进度并取图」。若提交超时，保留重试编号和原参数再次提交。修改提示词或参考图时清空重试编号。已有云端 `/generate`、`PROVIDER` 与云端表单独立运行，本地任务不会自动转发到云端。

在「本地图片处理」中选择抠图、2 倍超分或相对深度图。可以直接上传 PNG，也可以在上方「任务编号」中填写已完成的本地任务编号，再选「使用上方任务编号的结果」。点击「提交图片处理」，保存单独的处理任务编号，随后「查询处理进度并取图」。复用时 Gradio 服务端先下载并校验原图，同样受 4 MiB、每边 1536 像素的输入限制。换图或换操作后请清空处理重试编号。处理任务需要队列和 Windows Worker 同时支持对应操作。

### 部署

1. 先部署带图片接口的 `panghu-gpu-worker` 队列，并让可执行图片任务的 Windows 端接单。在队列的网络策略中允许 `txt2img` 命名空间中 `app=txt2img-proxy` 的 Pod 访问 TCP 8756。集群内部 HTTP 依赖受控网络，跨网络使用 HTTPS。
2. 通过既有 Secret 管理流程在 `txt2img` 中分别创建下表中的两个 Secret。使用独立强随机值，每个至少 32 个随机字节再编码为 URL 安全文本。不要复用语音或设备凭据。
3. 将 [configmap.yaml](k8s/configmap.yaml) 的 `GPU_IMAGE_QUEUE_URL` 设为 `http://panghu-gpu-worker.video-workbench.svc.cluster.local:8756`。重新构建 API 和 UI 镜像，更新 ConfigMap、[代理](k8s/deployment.yaml)及 [UI](k8s/ui-deployment.yaml) 并滚动重启。只验证构建可运行 `bash build.sh --no-push`。
4. 使用下方示例验证 202 提交、状态变化和 PNG 下载。未配置队列 URL、任一令牌缺失或两者相同时，本地接口返回 503。UI 启动时缺少调用令牌会隐藏本地表单。回退时清空队列 URL，撤下 UI 的调用令牌挂载并重启，保留队列中已提交的任务。

| Secret | 文件键 | 文件路径环境变量 | 持有者 |
| --- | --- | --- | --- |
| `txt2img-local-api` | `api.token` | `GPU_IMAGE_API_TOKEN_FILE` | 代理、Gradio 服务端和受信任的业务调用方 |
| `txt2img-local-producer` | `producer.token` | `GPU_IMAGE_PRODUCER_TOKEN_FILE` | 仅代理，值与 `video-workbench` 中队列的图片生产者令牌一致 |

每个部署仅供一个互信范围使用。所有持调用令牌的服务和能操作该 UI 的人员，知道任务编号后均可查询和下载对应成图。请限制 UI 登录、隔离内部 API，按需为不同团队部署独立队列和代理。令牌只由服务端读取。参考图会经过 Gradio 临时上传目录，UI 每 10 分钟清理超过一小时的缓存。提示词、参考图和成图在队列侧持久化，请安排存储配额和保留期限。上传前自行移除不希望共享的 PNG 元数据。

### 供其他服务复用的接口

三个接口均需 `Authorization: Bearer <调用令牌>`。指向 `txt2img-proxy` 集群内服务，提交 JSON 使用扁平字段。可在服务端使用以下示例。

```python
import base64
import hashlib
import os
import uuid
from pathlib import Path

import httpx

base = "http://txt2img-proxy.txt2img.svc.cluster.local:8000/v1/images/jobs"
token = Path(os.environ["GPU_IMAGE_API_TOKEN_FILE"]).read_text().strip()
request_id = "cover-" + uuid.uuid4().hex  # 业务系统先保存此编号，网络重试时复用
payload = {"request_id": request_id, "prompt": "山间有一座红色小屋，晨雾和松林"}
# 编辑模式可加入一张 PNG，并将提示词改为修改要求
# payload["image_base64"] = base64.b64encode(Path("reference.png").read_bytes()).decode()
# 抠图时改用下面的三字段请求。也可以把 cutout 换成 upscale 或 depth。
# payload = {"request_id": request_id, "operation": "cutout",
#            "image_base64": base64.b64encode(Path("source.png").read_bytes()).decode()}
with httpx.Client(headers={"Authorization": f"Bearer {token}"}, timeout=30,
                  trust_env=False, follow_redirects=False) as client:
    job = client.post(base, json=payload).raise_for_status().json()
    job_id = job["job_id"]  # 保存它，后续查询无需重新提交
    print(job_id)
    status = client.get(f"{base}/{job_id}").raise_for_status().json()
    print(status["state"], status["error"])
    if status["state"] == "completed":
        png = client.get(f"{base}/{job_id}/image").raise_for_status().content
        if hashlib.sha256(png).hexdigest() != status["image_sha256"]:
            raise ValueError("图片摘要不匹配")
        Path(f"{job_id}.png").write_bytes(png)
```

- `POST /v1/images/jobs` 返回 202，`request_id` 必填，1 到 128 个字符，以英文字母或数字开头，其余允许字母、数字和 `._:-`。重复提交相同请求返回原任务，内容冲突返回 409。建议用业务名前缀区分服务。
- 生图和编辑要求 `prompt` 为 1 到 1000 个字符。`width` 和 `height` 默认 512，各为 256 到 1344 之间的 32 的倍数，总像素不超过 1,048,576。`seed` 默认 42，范围 0 到 2147483647。`steps` 默认 25，范围 1 到 40。编辑时增加 `image_base64`。
- 图片处理只接受 `request_id`、`operation`、`image_base64` 三个必填字段。所有输入图片均为纯 Base64 编码的单张静态 PNG，最大 4 MiB，每边至多 1536 像素。整个 JSON 最多 6 MiB。
- `GET /v1/images/jobs/{job_id}` 返回 `state`、`attempts`、`error`、`image_sha256`、`request_id`、`job_id` 和创建、更新时间戳。图片处理任务另有 `operation` 字段。状态为 `queued` 或 `running` 时，隔几秒再查。遇到 `failed` 时检查错误码，完成后再下载。
- `GET /v1/images/jobs/{job_id}/image` 在 `completed` 时返回校验过 SHA-256 的 `image/png`。生图和编辑的输出最大 6 MiB。处理结果最大 24 MiB，每边至多 3072 像素。尚未完成会返回 409。鉴权失败返回 401，未知任务返回 404，超限或输入无效返回 413 或 422，队列不可达或结果校验失败返回 502。

| `operation` | 处理结果 |
| --- | --- |
| `cutout` | 抠图，RGBA PNG，透明区域在界面中显示为棋盘格 |
| `upscale` | 2 倍超分，宽高各翻倍，RGB 或 RGBA PNG |
| `depth` | 相对深度图，单通道 L 灰度 PNG，近亮远暗，不能用于测量绝对距离 |

已安装 `requirements.txt` 时运行 `python -m unittest -v test_local_images` 可离线验证路由、鉴权、输入输出限制及 UI 回调，无需显卡。

---

## 支持的提供商

| 提供商 | `PROVIDER` 值 | API Key 获取 | 默认模型 |
|--------|---------------|-------------|----------|
| **火山引擎方舟** | `ark` ✅ 默认 | [API Key 管理](https://console.volcengine.com/ark/region:cn-beijing/apiKey) | `doubao-seedream-3-0-t2i` |
| **Replicate** | `replicate` | [API Keys](https://replicate.com/account/api-tokens) | `stability-ai/stable-diffusion-3.5-medium` |
| **Together AI** | `together` | [API Keys](https://api.together.ai/settings/api-keys) | `stabilityai/stable-diffusion-xl-base-1.0` |
| **OpenAI** | `openai` | [API Keys](https://platform.openai.com/api-keys) | `dall-e-3` |
| **Stability AI** | `stability` | [API Keys](https://platform.stability.ai/account/keys) | `stable-diffusion-xl-1024-v1-0` |

---

## 快速开始

### 1. 设置 API Key

各平台共用同一个 Secret `txt2img-api-key`，切换提供商只需改 `PROVIDER` 变量。

```bash
cd panghu_agent/txt2img-proxy

# 交互式输入
bash deploy-txt2img.sh secret

# 或环境变量传入
API_KEY=你的密钥 bash deploy-txt2img.sh secret
```

### 2. 构建并部署

```bash
# 默认使用火山引擎方舟
bash deploy-txt2img.sh

# 也可以一步到位切换提供商
PROVIDER=replicate bash deploy-txt2img.sh
```

### 3. 调用测试

```bash
curl -s http://txt2img-proxy.txt2img.svc.cluster.local:8000/generate \
  -H "Content-Type: application/json" \
  -d '{"prompt": "一只橘猫在樱花树下睡觉", "size": "1024x1024"}' \
  | python3 -c "
import json, base64, sys
data = json.load(sys.stdin)
with open('output.png', 'wb') as f:
    f.write(base64.b64decode(data['images'][0]))
print('已保存 output.png', '模型:', data.get('model', ''))
"
```

### 4. 从其他服务调用

```python
import requests, base64

resp = requests.post(
    "http://txt2img-proxy.txt2img.svc.cluster.local:8000/generate",
    json={"prompt": "天安门日落, 中国水墨画风", "size": "1024x1024"},
)
data = resp.json()

img_bytes = base64.b64decode(data["images"][0])
with open("output.png", "wb") as f:
    f.write(img_bytes)
print("模型:", data["model"])
```

---

## 切换提供商

核心就是改 `PROVIDER` 环境变量，其他都不动：

```bash
# ── 火山引擎方舟（默认） ────────
PROVIDER=ark bash deploy-txt2img.sh deploy
# 或
PROVIDER=ark MODEL=doubao-seedream-5-0-260128 bash deploy-txt2img.sh deploy

# ── Replicate ───────────────────
PROVIDER=replicate bash deploy-txt2img.sh deploy

# ── OpenAI DALL-E ───────────────
PROVIDER=openai MODEL=dall-e-3 bash deploy-txt2img.sh deploy

# ── Together AI ─────────────────
PROVIDER=together bash deploy-txt2img.sh deploy

# ── Stability AI ────────────────
PROVIDER=stability bash deploy-txt2img.sh deploy
```

> **注意**：切换提供商不需要重新 build 镜像，只用 `deploy` 命令重启 Pod 即可。因为 API Key 都存在同一个 Secret `txt2img-api-key` 里，换平台时重新 `secret` 一下就行。

---

## 请求参数

```json
{
  "prompt": "一只猫",           // 必填，提示词
  "size": "1024x1024",         // 可选，图片尺寸
  "output_format": "png",       // 可选，png / jpeg
  "n": 1                        // 可选，生成数量 1-4
}
```

> `size` 格式取决于各平台：火山方舟支持 `2K` / `4K`，OpenAI 支持 `1024x1024` / `1792x1024`，SD 类平台用 `width x height`。

---

## 部署命令

| 命令 | 说明 |
|------|------|
| `bash deploy-txt2img.sh` | 构建镜像 + 部署 |
| `bash deploy-txt2img.sh build` | 仅构建镜像 |
| `bash deploy-txt2img.sh deploy` | 仅更新 K8s 部署 |
| `bash deploy-txt2img.sh secret` | 设置 API Key |
| `bash deploy-txt2img.sh rollback` | 回滚到上一个版本 |
| `bash deploy-txt2img.sh help` | 查看帮助 |

---

## 环境变量

| 变量 | 默认值 | 说明 |
|------|--------|------|
| `REGISTRY` | `arm-cluster-master:5000` | 私有镜像仓库 |
| `NAMESPACE` | `txt2img` | K8s 命名空间 |
| `TAG` | `latest` | 镜像标签 |
| **`PROVIDER`** | `ark` | 提供商: `ark` / `replicate` / `together` / `stability` / `openai` |
| **`MODEL`** | (空) | 模型 ID 覆盖，留空用默认模型 |
| **`API_KEY`** | (空) | 通用 API 密钥 |
| `ARK_BASE_URL` | `https://ark.cn-beijing.volces.com/api/v3` | 火山引擎方舟 API 地址 |
| `KUBECONFIG` | 默认 | K8s 配置文件路径 |

---

## 扩展：添加一个新的提供商

`server.py` 里加一个 `_call_xxx` 函数，然后在路由的 `call_map` 里注册就行，不改其他任何文件：

```python
async def _call_xxx(req: GenRequest) -> list[bytes]:
    """新平台"""
    model = MODEL or "default-model-id"
    # ... 调用逻辑 ...
    return images

# 在 generate() 的 call_map 里加一行:
# "xxx": _call_xxx,
```

---

## 文件结构

```
txt2img-proxy/
├── server.py              # FastAPI 应用（多提供商路由）
├── Dockerfile             # ARM64 Docker 镜像
├── requirements.txt       # Python 依赖
├── deployment.yaml        # K8s Deployment + Service 模板
├── deploy-txt2img.sh      # 构建 + 部署脚本
└── README.md              # 本文件
```
