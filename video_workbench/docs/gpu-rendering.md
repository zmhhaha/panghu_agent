# 2070 SUPER 视频渲染

镜头预览与普通整片导出在第一次认领时选择执行端。已提交的 ARM 渲染保持原路径。带 execution_mode 的历史录制导出沿用原渲染器。正式采用、分镜审核、配音和项目状态仍由工作台控制。

## 启用

工作台使用 GPU_WORKER_URL 连接私有队列。单独挂载 panghu-gpu-render Secret 的 producer.token，并让 GPU_RENDER_PRODUCER_TOKEN_FILE 指向该文件。GPU_RENDER_DEVICE_ID 设为 gpu2070super。GPU_RENDER_PROJECT_IDS 取项目编号列表或显式的星号，留空时新任务不走显卡。GPU_RENDER_FULL_FILM=1 开启普通整片。停用时先关闭新任务路由，保留凭据与地址直到原有任务收件或确认停止。

队列需要 GPU_RENDER_PRODUCER_TOKEN_FILE 和 GPU_RENDER_DEVICES_FILE。GPU_RENDER_DEVICE_MAP 将 gpu2070super 映射到 rtx2070super，让渲染、语音和生图共享物理设备锁。两类设备凭据独立。语音和图片在认领时优先，已运行的渲染不会中途抢占。

Windows 运行 python -m panghu_gpu_worker.render_worker。GPU_RENDER_URL 使用本地隧道地址，GPU_RENDER_DEVICE_TOKEN_FILE 只放本机设备凭据。GPU_RENDER_PYTHON 指向安装了 Playwright 和项目依赖的 Python，GPU_RENDER_PROJECT 指向本仓库根目录。GPU_RENDER_RUNTIME_CONFIG 是运维核准的源发布 JSON，仅含 image、runtime_fingerprint、trusted_host_sha256。GPU_RENDER_CHROME 为 Chromium 程序路径，GPU_RENDER_HYPERFRAMES_DIST 为冻结版本的 dist 目录，PATH 需要 Node、ffmpeg、ffprobe。保留服务器冻结时的 host 脚本字节和换行。工作台无需安装桌面渲染依赖。

## 校验与回退

工作台发送已冻结的快照。设备复核归档和源版本，使用沙箱浏览器、受限资源清单、Direct3D 11 与 H.264 NVENC。整片单次编码，按同一帧时钟混音，24 fps 对应每帧 2000 个 48 kHz 采样。每次定位仍比对两张 PNG，首中尾、场景切换、每秒锚点和重复定位保留 100 ms 等待，普通帧等待下一次绘制。普通帧可能漏掉迟发性变化。首中尾重新构造后再次比对。设备全解码，工作台另查媒体轨、时长、起点及摘要，并把 GPU 执行证据与原始发布身份分开保留。

离线、繁忙无法认领或已确认停止的失败可以转交集群。确认提交结果前只按原请求编号查询或取消。已领取后掉线且无停止证明时，保留原任务与设备锁，先核实设备进程树和原租约，避免双重执行。回传内容无法通过校验时禁止采用。

## 预览与整片的稳定性检查

预览和整片使用不同源镜像时，GPU_RENDER_RUNTIME_CONFIG 可写成包含 1 至 4 份上述发布记录的 JSON 数组。快照中的 image 必须唯一匹配，设备继续核对原运行环境与宿主脚本摘要。ARM 执行器可用 VIDEO_FILM_CAPTURE_PROFILES 按源镜像指定经验证的派生镜像。新任务记录实际镜像和配置摘要，已有任务继续按原绑定执行。

两端都对 SVG 文字启用几何精度并关闭字距微调和光学尺寸调整。显式写成 Georgia,serif 或 serif 的 SVG 文本优先使用 Arial 或 Liberation Sans，通用等宽字体优先使用 Courier New 或 Liberation Mono。指定的中文字体族不变。原来使用这些衬线字体的标题可能改变外观，采用前应复看断行与边界。

同帧两次截屏若有明显变化，保持当前帧位置，再间隔 100 毫秒各截一次，连续两次都与第二张匹配才采用第二张。首中尾重建必须与首次采集匹配。仅允许不超过画面 0.1% 的像素存在 RGB 舍入差异，单通道最多相差 2 级，透明度必须一致。重建有差异时同时保留两次截图摘要和差异统计。

新发生的 GPU 比帧失败会把任务编号、阶段、全片帧号（从 0 开始）、比较类型及可用的差异统计带回工作台，转交 ARM 后仍可查。两张对比图只存设备本机的 %LOCALAPPDATA%/PanghuGPU/render-failures/<任务编号>/，最多保留 8 组，新增时清理超过 7 天的记录。ARM 的失败现场保存在对应任务的输出卷中。旧任务无法补录已清理的现场。
