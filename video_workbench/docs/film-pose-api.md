# 受约束的二维表演 API

> 用于历史任务复现和独立研究。新正式镜头的动作检查见[画面评价方案](canvas-motion-visual-review.md)。

离线 ES module，发布路径 `/project/assets/film_pose.mjs`。不绑定人物、画风或动作，不访问网络。角度为弧度；模型坐标、接触目标和模型碰撞体使用同一二维空间。投影只改变屏幕坐标，不改变骨长。

示例的线段和圆点只演示接口，不是人物交付稿。应把求解点用于原有袖子、四肢、手脚的美术回调，保留锁定角色原画与身体，并在同帧调用该角色资源的真实 draw，不能用示例火柴人替代人物。

```js
import {createCharacter, drawPoseLayers} from '/project/assets/film_pose.mjs';

// 放在模块初始化处。角色 id、骨长、局部肩/髋锚点、宽度和体块不可中途改变。
const actor = createCharacter({
  id: 'actor_a',
  limbs: {
    arm: {lengths: [40, 38], anchor: [0, 0], side: 1, joint: [.04, 2.8]}
  },
  bodies: [{id:'torso', a:[-10, 10], b:[-10, 45], radius:9, allowParts:['upper']}]
});
const line = (ctx, s) => {
  ctx.beginPath(); ctx.moveTo(...s.a); ctx.lineTo(...s.b);
  ctx.lineWidth = s.radius * 2; ctx.stroke();
};
const hand = (ctx, s) => {
  ctx.beginPath(); ctx.arc(...s.point, s.radius, 0, Math.PI * 2); ctx.fill();
};

function paint(ctx, localFrame, target, drawTorso) {
  const pose = actor.solve('arm', {
    frame: localFrame, root: [80, 80], rotation: 0,
    target, mode: 'ik', layers: {upper:-1, lower:1, end:2}
  });
  drawPoseLayers(ctx, [
    {pose, part:'upper', draw:line},
    {layer:0, draw:drawTorso}, // 身体、桌面或道具可插在任意层
    {pose, part:'lower', draw:line},
    {pose, part:'end', draw:hand}
  ]);
  // 无需插层时等价写法：actor.draw(pose,{upper:line,lower:line,end:hand},ctx)
}
```

`createCharacter({id,limbs,bodies?})` 返回冻结的角色接口。每个 limb 的 `lengths:[上节,下节]` 必须为正数；`anchor:[x,y]` 是固定的角色局部锚点，`root` 与 `rotation` 统一移动身体及体块。`side:1|-1` 指定弯折侧；`joint:[最小弯折,最大弯折]` 默认 `[.04,2.8]`，0 表示伸直。可指定正数 `widths:[上节半径,下节半径,端点半径]`，默认按骨长生成。身体是局部胶囊体，可为肩膀连接明确允许 `allowParts`。不同 limb 以相同 `root/rotation` 保持身体连接；这是调用者统一的身体位姿。

`solve(name,options)` 返回深度冻结的 `{character,limb,frame,model,screen,angles,lengths,parts,evidenceId}`。`model` 与 `screen` 均依次为根关节、中间关节、端点。`mode:'fk'` 使用 `angles:[朝向,弯折]`；`'ik'` 使用 `target:[x,y]`；`'mix'` 以 `mix:0..1` 在 FK 与 IK 角度间混合，骨长不插值。接触、碰撞均检查实际求解点。目标够不到时保留骨长及关节范围并记录风险；不能通过硬拉长手臂去碰目标。接触目标够不到是硬错误。需要移动身体、调整道具或改变动作计划。

`parts.upper/lower` 为 `{a:[x,y],b:[x,y],radius,layer,model:{a,b}}`；`parts.end` 为 `{point:[x,y],radius,layer,model:[x,y]}`。回调拿到的就是求解后的屏幕点。三个部分均须经回调绘制；回调必须同步，使用收到的 Canvas 2D context 实际执行 `stroke/fill/drawImage/fillRect/strokeRect/fillText/strokeText`。空回调、漏画、重复画同一部分或拿旧帧姿态充数均报错。工具不能验证任意回调是否忠实使用每个点，最终外观仍需视觉复核。

真实浏览器预览必须使用原生 Canvas 2D context。绘制目标应在当前 mount(root) 内，或在同一帧绘制后，通过真实 drawImage 链路转绘到 root 内可见画布，支持像素风低分辨率工作画布。普通对象的同名空方法、未合成的离屏画布都不算证据。人物及身体/道具插层回调均收到原生 ctx，可以继续调用锁定角色的绘制器。

`createCharacter` 可额外指定固定 `source:'assets/.../character.mjs'`。只有一个必需角色路径时自动关联；多个必需路径时，每个角色都必须明确绑定自己的锁定资源路径。每个必需路径在每帧必须有对应完整姿态绘制或显式 hold；真实姿态绘制还须有同帧该锁定资源的观测绘制。计数器按原有像素变化规则工作：逐帧重画应先清画布；静止保留的画面应显式 still。源码未绘制、绑定陌生路径或漏掉某个必需角色都会给出具体错误。

`projection:{origin:[x,y],scale,yaw,pitch,depth,focal}` 为可选的弱透视平面投影，默认恒等变换。统一深度缩放加平面旋转允许自然缩短；缩短不会触发骨长错误，明显缩短产生视觉风险。单独导出的 `weakProject(point,projection)` 使用同样的投影。

同一角色同一帧所有肢体的归一化 projection 参数必须一致，避免两臂分别使用相互矛盾的镜头。同一 contact.id 的各角色也必须拥有一致的模型目标与投影后的屏幕目标。

`contact:{id,point:[x,y],phase:'attach'|'hold'|'release',tolerance?}` 指定手或脚与物件/地面的接触。所有角色在同一帧对同一 id 必须使用完全相同的模型空间目标，适用于双人同抓物件。先 attach，再 hold，最后 release；接触检查实际端点。`tolerance` 最大为较短基准骨长的 5%，默认较长当前骨长的 1%。脚步落地同样使用该接口。

`obstacles` 是外部胶囊体列表：`{id,a:[x,y],b:[x,y],radius,space:'model'|'screen',layer?,allowParts?}`。模型空间穿入体块是硬错误，屏幕重叠只是风险，不能把前后遮挡误判成骨长或真实穿模。屏幕障碍须给出 `layer`；交叠且在前方时跟踪遮挡变化。缺少体块或局部锚点分别产生风险，不能声称已经验证这些约束。为兼容自主绘制的旧人物，无 `limb.anchor` 时可传动态 `solve.anchor`，但始终产生 `anchor_unbound` 风险。跨角色体块碰撞须将对方实际体块提供为 obstacles，不猜测角色深度。

短暂艺术夸张只能声明 `exaggeration:{id,purpose,start,end,recoverBy,scale:[上节倍率,下节倍率]}`。必须有至少 8 字符目的说明、整数帧窗口、最多 48 帧持续时间、结束后 1–24 帧的恢复期限，以及各节 `.8..1.2` 的倍率。窗口及倍率不能中途换写；恢复帧必须真正求解并完整绘制基准骨长，静止声明不能清除恢复义务。仍遵守自然关节范围、接触和碰撞约束。整段都会留下视觉风险与开始/恢复事件。

`actor.hold({kind:'still'|'offscreen'|'closeup',reason,frame?})` 是整个人物当帧不求解时的显式说明。reason 至少 4 个字符。still 要求上一帧已有完整绘制或有效 still，不能用于首次出现或尚待恢复的夸张。画外和特写始终留下视觉复核风险；仍有接触的静止帧标记接触未复核。同一角色同帧不能同时 hold 与 solve。已经声明的每个 limb 每帧都须完整绘制，或对整个角色显式 hold。整段只有画外/特写说明不能当作关节检查证据。

宿主专用 `createPoseMonitor(frameCount)` 必须在加载作者之前调用，依次执行 `begin(localFrame)`、作者渲染、`end()`，结束执行 `finish()`。报告为 `{frames,errors:[{frame,code}],risks:[{frame,code}],events:[{frame,code}]}`，各最多 24 项，优先保留重要信息。code 为 1–40 位小写字母/数字/下划线。硬错误与风险跨连续帧按 code 去重，保留首帧；事件保留接触前/当时/后、最大弯折和遮挡变化。角色/肢体代码后缀为稳定哈希；`actor.evidenceId(name)` 返回对应肢体后缀。重复安装监视器会记录并抛出 `monitor_reinstalled`，不能清空报告或取得原实例。所有校验异常先写入报告，宿主可捕获后继续 end 并返回给作者。

无监视器的正式导出或随机截图同样可以 `solve(...,{frame:localFrame})`、draw、hold，使用同一几何。frame 可省略（默认当前离线帧、初始为 0）；随机访问应显式指定。纯绘制不冒充完整逐帧检查，也不积累监视证据。

浏览器宿主实际调用 `createPoseMonitor(frameCount,{root,sources:[资源相对路径],readSource:path=>真实绘制计数})`。这些参数由宿主在作者加载前提供。每帧内部读取各锁定角色的计数并核对姿态对应关系；对外仍只返回原本请求截图帧的绘制记录，不增加额外绘制次数。没有 DOM root 的 Node 用法只用于几何测试，不能作为浏览器绘制证据。

整段只有 hold 时，会返回 `geometry_unobserved_<资源哈希>` 风险；特写可以进入视觉复核，但没有宣称通过关节运动检查。离线正式渲染的 frame 允许任何安全整数，包含 entering 转场的负 local_frame；有监视器的预览仍严格使用 0..frameCount-1 的连续帧。
