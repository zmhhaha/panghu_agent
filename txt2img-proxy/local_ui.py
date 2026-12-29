"""Server-side Gradio callbacks. The browser never receives either bearer token."""
import base64
import io
import os
import uuid

from fastapi import HTTPException
from PIL import Image

from local_images import ImageClient, ImageProcessRequest, ImageRequest, MAX_REFERENCE, token_file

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
OPERATIONS = {"cutout": "抠图", "upscale": "2 倍超分", "depth": "相对深度图"}
PROCESS_STATES = {**STATES, "running": "正在处理", "failed": "处理失败", "completed": "处理完成"}


def client():
    return ImageClient(os.getenv("API_BASE", DEFAULT_API), token_file("GPU_IMAGE_API_TOKEN_FILE"))


def describe(job):
    state = (f"{OPERATIONS[job.operation]} · {PROCESS_STATES[job.state]}"
             if job.operation else STATES[job.state])
    text = f"{state} · 已尝试 {job.attempts} 次"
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


async def submit_processing(operation, source, upload, job_id, retry_id):
    request_id = (retry_id or "").strip() or "ui-" + uuid.uuid4().hex
    try:
        api = client()
        if source == "job":
            if not (job_id or "").strip():
                return "", "请先在上方填写原图的任务编号。", "", retry_id
            original = await api.status(job_id.strip())
            if original.state != "completed":
                return "", "原图暂不可用。" + describe(original), "", retry_id
            data = await api.download(original)
        elif source == "upload":
            data = upload
        else:
            raise ValueError
        if not data or len(data) > MAX_REFERENCE:
            raise ValueError
        item = ImageProcessRequest(request_id=request_id, operation=operation,
                                   image_base64=base64.b64encode(data).decode())
    except ValueError:
        return "", "请选择处理方式，使用单张 PNG，最大 4 MiB，每边最多 1536 像素。", "", retry_id
    except HTTPException as exc:
        return "", ERRORS.get(exc.status_code, "读取原图失败，请检查上方任务编号并重试。"), "", retry_id
    try:
        job = await api.submit(item)
        return job.job_id, describe(job) + "。请保存处理任务编号，稍后查询取图。", "", ""
    except HTTPException as exc:
        return "", ERRORS.get(exc.status_code, "提交未确认，请保留重试编号并用原参数重试。"), "", request_id


def result_html(job, data):
    # Return a single full-resolution copy in the download link. Large previews
    # are resized in memory and never stored at a shared Gradio path.
    src = "data:image/png;base64," + base64.b64encode(data).decode()
    preview = src
    if len(data) > 512 * 1024:
        output = io.BytesIO()
        with Image.open(io.BytesIO(data), formats=["PNG"]) as image:
            image.thumbnail((768, 768))
            image.save(output, format="PNG")
        preview = "data:image/png;base64," + base64.b64encode(output.getvalue()).decode()
    style = "display:block;max-width:100%;height:auto"
    if job.operation == "cutout":
        style += ";background:repeating-conic-gradient(#ddd 0% 25%, #fff 0% 50%) 0/24px 24px"
    return (
        f'<a href="{src}" download="{job.job_id}.png">下载原始 PNG</a>'
        f'<img alt="图片结果" style="{style}" src="{preview}">'
    )


async def query_local(job_id):
    try:
        api = client()
        job = await api.status((job_id or "").strip())
        if job.state != "completed":
            return describe(job), ""
        data = await api.download(job)
        return describe(job), result_html(job, data)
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
    with gr.Accordion("本地图片处理 · 抠图、2 倍超分、相对深度图", open=True):
        gr.Markdown("抠图保留透明背景，超分把宽高各放大 2 倍。深度图近亮远暗，仅表示相对远近。")
        with gr.Row():
            with gr.Column():
                operation = gr.Radio(label="处理方式", value="cutout",
                                     choices=[(label, key) for key, label in OPERATIONS.items()])
                source = gr.Radio(label="图片来源", value="upload",
                                  choices=[("上传 PNG", "upload"), ("使用上方任务编号的结果", "job")])
                upload = gr.File(label="原图 · 单张 PNG · 最大 4 MiB · 每边最多 1536 像素",
                                 file_types=[".png"], type="binary")
                process_retry = gr.Textbox(label="处理重试编号（新任务留空）")
                process = gr.Button("提交图片处理", variant="primary")
            with gr.Column():
                process_id = gr.Textbox(label="处理任务编号（可粘贴先前的编号）", show_copy_button=True)
                process_check = gr.Button("查询处理进度并取图")
                process_state = gr.Textbox(interactive=False, label="处理状态")
                result = gr.HTML()
        source.change(lambda value: gr.update(visible=value == "upload"), source, upload, api_name=False)
        process.click(submit_processing, [operation, source, upload, job_id, process_retry],
                      [process_id, process_state, result, process_retry], api_name=False)
        process_check.click(query_local, [process_id], [process_state, result], api_name=False)
