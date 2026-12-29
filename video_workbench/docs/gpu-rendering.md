# 2070 SUPER 视频渲染

镜头预览与普通整片导出在第一次认领时选择执行端。已提交的 ARM 渲染保持原路径。带 execution_mode 的历史录制导出沿用原渲染器。正式采用、分镜审核、配音和项目状态仍由工作台控制。

## 启用

工作台使用 GPU_WORKER_URL 连接私有队列。单独挂载 panghu-gpu-render Secret 的 producer.token，并让 GPU_RENDER_PRODUCER_TOKEN_FILE 指向该文件。GPU_RENDER_DEVICE_ID 设为 gpu2070super。GPU_RENDER_PROJECT_IDS 取项目编号列表或显式的星号，留空时新任务不走显卡。GPU_RENDER_FULL_FILM=1 开启普通整片。停用时先关闭新任务路由，保留凭据与地址直到原有任务收件或确认停止。

队列需要 GPU_RENDER_PRODUCER_TOKEN_FILE 和 GPU_RENDER_DEVICES_FILE。GPU_RENDER_DEVICE_MAP 将 gpu2070super 映射到 rtx2070super，让渲染、语音和生图共享物理设备锁。两类设备凭据独立。语音和图片在认领时优先，已运行的渲染不会中途抢占。

Windows 运行 python -m panghu_gpu_worker.render_worker。GPU_RENDER_URL 使用本地隧道地址，GPU_RENDER_DEVICE_TOKEN_FILE 只放本机设备凭据。GPU_RENDER_PYTHON 指向安装了 Playwright 和项目依赖的 Python，GPU_RENDER_PROJECT 指向本仓库根目录。GPU_RENDER_RUNTIME_CONFIG 是运维核准的源发布 JSON，仅含 image、runtime_fingerprint、trusted_host_sha256。GPU_RENDER_CHROME 为 Chromium 程序路径，GPU_RENDER_HYPERFRAMES_DIST 为冻结版本的 dist 目录，PATH 需要 Node、ffmpeg、ffprobe。保留服务器冻结时的 host 脚本字节和换行。工作台无需安装桌面渲染依赖。

## 校验与回退

工作台发送已冻结的快照。设备复核归档和源版本，使用沙箱浏览器、受限资源清单、Direct3D 11 与 H.264 NVENC。整片单次编码，按同一帧时钟混音，24 fps 对应每帧 2000 个 48 kHz 采样。每次定位仍比对两张 PNG，首中尾、场景切换、每秒锚点和重复定位保留 100 ms 等待，普通帧等待下一次绘制。普通帧可能漏掉迟发性变化。首中尾重新构造后再次比对。设备全解码，工作台另查媒体轨、时长、起点及摘要，并把 GPU 执行证据与原始发布身份分开保留。

离线、繁忙无法认领或已确认停止的失败可以转交集群。确认提交结果前只按原请求编号查询或取消。已领取后掉线且无停止证明时，保留原任务与设备锁，先核实设备进程树和原租约，避免双重执行。回传内容无法通过校验时禁止采用。
