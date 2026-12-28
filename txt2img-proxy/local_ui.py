"""Server-side Gradio callbacks. The browser never receives either bearer token."""
import base64
import os
import uuid

from fastapi import HTTPException

from local_images import ImageClient, ImageRequest, MAX_REFERENCE, token_file

DEFAULT_API = "http://txt2img-proxy.txt2img.svc.cluster.local:8000"
ERRORS = {
    404: "找不到任务，请检查任务编号。",
    409: "请求编号与原任务冲突。修改内容后请清空重试编号。",
    413: "图片或请求太大。",
    422: "请检查编号、提示词、尺寸和参考图格式。",
    429: "服务繁忙，请稍后重试。",
}
STATES = {
    "queued": "已排队，等待显卡接单",
    "running": "正在生成",
    "failed": "生成失败",
    "completed": "生成完成",
}


def client():
    return ImageClient(os.getenv("API_BASE", DEFAULT_API), token_file("GPU_IMAGE_API_TOKEN_FILE"))


def describe(job):
    text = f"{STATES[job.state]} · 已尝试 {job.attempts} 次"
    if job.error:
        text += f" · {job.error}"
    return text


async def submit_local(prompt, width, height, seed, steps, reference, retry_id):
    request_id = (retry_id or "").strip() or "ui-" + uuid.uuid4().hex
    try:
        if reference is not None and len(reference) > MAX_REFERENCE:
            raise ValueError
        # Gradio sliders may yield integral floats on a browser round trip.
        width, height, seed, steps = [
            int(n) if isinstance(n, float) and n.is_integer() else n
            for n in (width, height, seed, steps)
        ]
        item = ImageRequest(request_id=request_id, prompt=(prompt or "").strip(),
                            width=width, height=height, seed=seed, steps=steps,
                            image_base64=base64.b64encode(reference).decode() if reference is not None else None)
        job = await client().submit(item)
        return job.job_id, describe(job) + "。请保存任务编号，稍后点击查询取图。", "", ""
    except ValueError:
        return "", "请检查提示词、尺寸、种子、步数、重试编号和参考 PNG。", "", retry_id
    except HTTPException as exc:
        return "", ERRORS.get(exc.status_code, "提交未确认，请保留重试编号并用原参数重试。"), "", request_id


async def query_local(job_id):
    try:
        api = client()
        job = await api.status((job_id or "").strip())
        if job.state != "completed":
            return describe(job), ""
        data = await api.download(job)
        # Only validated PNG bytes and a hexadecimal ID are interpolated here.
        # No shared image path or public Gradio file URL is needed.
        src = "data:image/png;base64," + base64.b64encode(data).decode()
        return describe(job), (
            f'<a href="{src}" download="{job.job_id}.png">下载原始 PNG</a>'
            f'<img alt="生成结果" style="max-width:100%;height:auto" src="{src}">'
        )
    except HTTPException as exc:
        return ERRORS.get(exc.status_code, "查询或图片校验失败，请核对配置或稍后重试。"), ""


def local_panel(gr):
    if not token_file("GPU_IMAGE_API_TOKEN_FILE"):
        return
    gr.Markdown("## 本地 GPU 生图与编辑\n输入提示词生成一张图片。上传参考 PNG 后，提示词描述要做的修改。")
    with gr.Row():
        with gr.Column():
            prompt = gr.Textbox(label="提示词（最多 1000 字符）", lines=3)
            reference = gr.File(label="可选参考图 · 单张 PNG · 最大 4 MiB · 每边最多 1536 像素",
                                file_types=[".png"], type="binary")
            gr.Markdown("宽高均为 32 的倍数，乘积不超过 1,048,576。建议先用 512 × 512。")
            with gr.Row():
                width = gr.Slider(256, 1344, value=512, step=32, label="宽")
                height = gr.Slider(256, 1344, value=512, step=32, label="高")
            with gr.Row():
                seed = gr.Number(value=42, precision=0, minimum=0, maximum=2147483647, label="种子")
                steps = gr.Slider(1, 40, value=25, step=1, label="步数")
            retry_id = gr.Textbox(label="重试编号（新任务留空，提交超时会自动填入）")
            submit = gr.Button("提交到本地显卡", variant="primary")
        with gr.Column():
            job_id = gr.Textbox(label="任务编号（可粘贴先前的编号）", show_copy_button=True)
            check = gr.Button("查询进度并取图")
            state = gr.Textbox(interactive=False, label="任务状态")
            image = gr.HTML()
    submit.click(submit_local, [prompt, width, height, seed, steps, reference, retry_id],
                 [job_id, state, image, retry_id], api_name=False)
    check.click(query_local, [job_id], [state, image], api_name=False)
