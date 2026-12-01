# 按视觉需求选择技法与混合渲染

## 2026-12-01：按视觉需求选择技法与混合渲染

用户补充：同一影片的不同部分可以使用 Canvas、Three.js、SVG；当一种方法不能充分表现目标时，可以换法。引擎选择应服从画面目标，画风、对象、光照与时间连续性应贯穿不同实现。混用是可选能力，不要求每镜头或每部作品使用多个引擎，也不把 Three.js 或任何单项技术当作美观保证。

### 已核实的现状

实际 WB 源码为 `060a37cfe514d828e28fa235c46b2e378ab50c8b`，部署镜像 digest 为 `c9d78f60673207071c802d2a0b89457f1f789f2d67a61e9364e769ee12a6b932`。只读查询确认 `VIDEO_SPATIAL_FOUNDATION_PLANNING_ENABLED=1`。本次 DSH 的九个原始及修订模块都收到 `allowed_engines=['html-svg']`，并有“Use exactly intent.engine”的指令。因此，此片的 SVG 选择已成为整片硬约束，作者无法在后续模块直接改用 Three.js 或 Canvas。

限制从顶层 `rendering_intent.engine` 经 joint plan/project/run 传入每个模块，最后由 singleton 校验执行。它既涉及策划提示，也涉及严格合同、持久化与作者准入，不能仅改一句 prompt 或补一条 WikiSkill 就认为已经解除。

正式 film 宿主按模块读取 engine，具备跨镜头不同引擎的执行基础。Three realm 已允许 WebGL2、Canvas2D 以及 SVG/HTML；Canvas realm 可组合 Canvas2D 和 SVG/HTML；html-svg realm 禁止 Canvas。因此，同镜头优先在一个已准入、拥有资源生命周期的模块内组合几何、材质和屏幕标注，不必先引入任意多 iframe 图层图。六个 film 宿主及相关 runtime 的源码摘要已与实际部署指纹核对。

当前只有绝对帧/时间及普通 states 的共同传递，没有跨 iframe 共享 Three 对象、GPU 深度缓冲、相机或纹理的合同。iframe 背景透明也不代表已支持带 alpha 的视频母版。正式水墨库的 Canvas 执行要求仍需按真实库兼容性处理，不能因 Three 允许 2D context 就宣称所有 Canvas 库已经可直接在 Three 中使用。

### 选择粒度与实现原则

1. 策划先描述每个镜头需要的构形、材质、空间、光照、运动和标注效果，再为该镜头选择实际可用的宿主与组合。整片级约束保留风格、色彩、世界与连续性，不把一个 engine 自动传播为所有镜头的唯一实现。
2. 一镜头内的几何与深度由明确的拥有者维护。Three 几何可以承接 Canvas 生成的合规纹理，并与 SVG 标注组合；屏幕文字需声明固定屏幕位置或三维锚点投影，以及始终置前或经过遮挡判断。所有组成部分使用同一绝对帧、视口和比例约定。
3. 独立模块之间按计划交接可重建的对象/相机/锚点数据、种子和不可变资产。真正需要共同深度检测的物体应归入同一个深度体系；跨模块合成必须有明确的顺序、覆盖、alpha 与遮挡策略。
4. 只有存在效果不足或能力不匹配的证据时，才在原目标与已有预算内考虑换实现。优先复用共同空间、有效资产和已验证部分，修订受影响的源码与边界。切换需留新计划/模块身份和原因，历史冻结产物保留原义；不自动切换整片，也不强制生成多套候选来证明混用。

可选例子：太阳/地球的体积、材质和光照由 Three.js 表现，轨迹、标注与算式用 SVG；水墨可用共享三维骨架指导 Canvas 笔墨，再配 SVG 题字；噪声、云雾或局部纹理可由 Canvas 绘制并缓存。它们是按目标选择的组合示例，不是固定题材必须遵守的配方。

### 框架、学习库与 WikiSkill 的分工

框架承担每镜头选择合同、真实能力准入、统一时间、坐标/相机投影约定、层序/覆盖/遮挡、资源所有权、确定性重放和有界修订。图片学习、视频学习、效果库应共用“目标效果—实际实现—适用边界—证据”的描述，记录真实使用的后端与组合，并区分观察、推断和复现。

WikiSkill 提供适用场景、具体技法、相对参数、兼容范围、代价、失败表现和替代做法；既有 Canvas 示例可启发 Three 材质，但具体代码及库依赖仍需真实兼容验证。方法与参考实现的 engine 标签不能变成整片强制选择。创作者可选用、组合、改造或自行提供更好的实现，不增加用库次数或混用次数配额。

评价沿用原有标准及统一采样，判断目标效果、空间关系、可读性和连续性；技术种类和引擎名称不计入加减分。本次不新增评价版本，不自动重做影片、发布 WikiSkill 或把正式片收进学习库。

### 后续代码与验收范围

需要同步调整 plan schema、project/run 存储、每镜头能力与资源 offer、作者/transition 输入及 singleton 校验，按真实能力分别冻结。资源生产规划继续承担资产生产与 placement，不用 Manim 资源规划替代绘图引擎选择。

验收应包含不同引擎的相邻镜头、同一 Three 模块的 WebGL/Canvas/SVG 合成、标注投影与遮挡、最终像素贡献、背景覆盖、边界连续、资源释放及预算。顺序、重复、逆向和随机 seek 需与 fresh 重建对照，尤其覆盖 persistent 模式从单一右镜头逆向重入重叠区时的真实 DOM 层序。源码静态分析已提示此处可能存在层序风险，但本次未运行复现，不把它登记为已证实或已修复。

本轮完成的是部署/源码核查、设计和规格更新。逐镜头选择及通用混合合成的调整尚未实现或上线；既有九个 SVG 模块不作为混用实证。后续需有对应技术与实际画面证据，技术可用、模型声明采用和艺术认可分别记录。

### 源码与证据定位

- `agent_service/profiles/video_joint_plan_contract.py:132`。
- `agent_service/spatial_rendering_contract.py:41`。
- `video_workbench/production_run_store.py:785`。
- `video_workbench/film_creation_store.py:736`。
- `agent_service/profiles/video_animation_film_module_spatial.py:16`。
- `video_workbench/motion_renderer/hyperframes_film.mjs:31`。
- `video_workbench/motion_renderer/hyperframes_film_realm_guard.mjs:27`。
- `video_workbench/formal_drawing_libraries.py:103`。

本地只读开关记录：`D:/codex-work/operations/mixed-rendering-design-20261201/actual-planning-flag.json`。
实际模块与运行指纹：本轮最终媒体目录的 `source.json`、`module-*.json`、`provenance.json`，及单 WB 发布的 `verify-1796100224525798200.json`。
