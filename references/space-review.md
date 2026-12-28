# 逐间复查与样例

先在原图标出每个空间、边界、开敞处与相邻关系。核定轴线、墙厚、柱边、洞口和量距基准后，才将信息整理成 JSON。脚本读取这些数据，无法单凭一张扫描图确定每个尺寸或构件用途。天正智能对象、楼梯、曲墙、复杂偏心墙、异形柱和完整标注需在对应 CAD 环境另行处理。

## 四室练习

[四室合成图](../scripts/examples/four_rooms.json)含 7 段墙、3 根矩形柱、4 樘门和 1 樘窗。甲乙两室南墙厚度分别为 200 和 160 mm，中心线分别在 Y=0 和 Y=20，室内面都在 Y=100。应核对内面共线，保留轴线差与外侧错台。东南角 W6 和 W2 的内外面交点分别给定为 (5900, 100) 和 (6100, -60)，核对两面接齐。柱边造成凹角，正交的房间也可能不是矩形。

命令从解压后的技能根目录运行。以下为 PowerShell 示例。先将 `$out` 设为项目中未使用的新绝对路径，所有报告和图纸都写到技能目录以外。示例尺寸和限值只供练习。

```powershell
python -B -X utf8 scripts/check_runtime.py
python -B -X utf8 scripts/cad_batch.py --input scripts/examples/four_rooms.json --output "$out/four" --work "$out/work"
python -B -X utf8 scripts/recheck_plan.py --input scripts/examples/four_rooms.json --dxf "$out/four/plan.dxf" --report "$out/recheck.json"
```

如已核定 AutoCAD Core Console 的可执行文件路径，将其赋给 `$cad`，可另跑以下命令。过程目录必须独立，重开时保存的 DWG 与回读 DXF 的哈希见 `result.json` 的 `dwg_reopen`。

```powershell
python -B -X utf8 scripts/cad_batch.py --input scripts/examples/four_rooms.json --output "$out/native" --work "$out/native_work" --accoreconsole "$cad"
python -B -X utf8 scripts/recheck_plan.py --input scripts/examples/four_rooms.json --dxf "$out/native_work/plan.reopened.dxf" --report "$out/native_check.json"
```

先看 `plan.png` 的房名与门窗号，再打开实际 `plan.dxf` 或 `plan.dwg`。核对洞口未被填墙，柱边无穿越，墙体没有偏移。重开 DWG 后若又编辑过，须在 CAD 中重新导出同一版 DXF，再用新报告路径复查。旧的回读文件只对应保存时的版本。没有 AutoCAD 时只能报告 DXF 结果。

## 如何读结果

1. **先看空间。** `result.json` 的 `room_review` 来自 DXF，选用 AutoCAD 后还要查 `dwg_room_review` 的 `checked_from` 是否为 `DWG_DXFOUT`。四室样例应有 `virtual_caps=5`、`clear_spaces=4`、`all_seeded_once=true`。逐项对照 `point_results` 的轴线分区和净空归属。每处都应恰有一个种子。检查 `spaces` 内的净面积、房名、角点和非直角偏差。净面积按验算中封口后的几何计算，不作法定面积依据。
2. **再看墙柱与门窗。** `wall_runs` 复量指定墙面，`wall_continuity` 筛查相邻墙段的偏移，`columns` 记录柱边与宿主墙。`verified_jambs` 给出洞口两侧净宽及角点。同侧洞边可由连续通直的多段线段组成。`jamb_segments` 记录各侧段数。洞边弯折、中断或洞内存有墙柱时不虚封，按 `opening_failures` 核查。验算临时封口不写入 CAD。`opening_symbols`、`opening_relationships` 和 `door_motion` 用于复查块、相邻侧及门扇运动。`clear_door_access` 仅检查已建门洞的连通性。门扇按无厚度直线扫过 90°，需另核五金、实际净宽和同时开启。
3. **分别看几何与文字。** `review_status` 或独立报告的 `status` 为 `seeded_geometry_checked` 时已完成模型内的逐间检查。`geometry_checked_with_notes` 须逐条查 `review_items`。`seeds_unverified` 表示未指定有效的逐间验证方式。`review_required` 需查 `issues` 或 `error`。独立复查命令对后两种状态返回 2。出图命令可能直接拒绝冲突数据，即使有中间文件也不得当成完整交付。`annotation_status` 单独判断，DXF 文字框为估算，AutoCAD 回读可查 `annotations.methods` 的 `AutoCAD_TEXTBOX`。另一台机器的字体、打印和显示仍须复核。
4. **查出图图层。** `model_layer_states` 列出模型空间使用的受控图层和打印开关。即使种子和净空均正确，墙、柱、门窗图层被设为不打印仍会触发 `review_required`。房名、门窗号、用途说明和估算提醒归入 `annotation_status`。检查 `layer_plot_disabled` 和 `review_notice_count`，并复核文字位置。独立复查退出码只对应几何状态。布局视口、打印样式、遮挡和成品可读性须另查。

## 输入约定

以 [两室例](../scripts/cad_batch_example.json) 和四室例为准。使用 `units=mm`，`purpose=demo` 用于合成练习，`field_review` 用于有依据的项目复核。`evidence` 标明 `source`、`estimated` 或 `demo`。现场复核禁用练习数据。估算须获允许，并注明依据和待核项。

- `walls` 按 `start` 到 `end` 给出直墙中心线，墙厚 `thickness` 向两侧均分。轴向墙用 `orthogonal`，图载斜墙或需原样保留的方向用 `as_drawn`。同一墙穿过矩形柱时保持轴线连续。`columns` 逐柱给 `id`、`center`、`size`、`walls`、`evidence`、`ref`，尺寸按 X、Y 顺序，独立柱的宿主清单为空。墙体轮廓有内环时按嵌套关系扣除孔洞。
- 按源图指定 `expected_spaces`。推荐 `room_seeds` 逐间给唯一 `id`、`point` 和 `evidence`。仅当房名点与净空逐一对应时，可改用 `labels_as_seeds=true`，二者互斥。旧输入只有 `room_labels` 时不会自动认定为种子。需要避让文字可在同一房内另填 `display_point`，保留 `point`。
- `openings` 给出宿主 `wall`、轴线上 `center`、净宽 `width` 与类型 `kind`。门的 `swing` 从墙起点朝终点看取 `left` 或 `right`，铰链位于靠起点的洞边。可作 `adjacency` 核对，`left`、`right` 取种子 ID 或 `$outside`，门可核对 `opens_into`，附 `ref`。`outside_access_doors` 仅填已核定的对外入口门号。
- `wall_runs` 逐组给 `id`、`members`、`coord`、`feature`、`value_mm`、`tolerance_mm` 和 `ref`。`coord` 取垂直于墙的 x 或 y 坐标。`axis` 为中心线，`min_face` 和 `max_face` 按坐标大小区分，与绘制方向无关。没有控制依据时，偏差只列待核。

- 对斜墙或异厚墙的两墙转角，先查 `review_items` 的 `confirm_wall_corner`。缺依据时按原端部方头轮廓保留并待核。有原图证据要求两侧墙面相交时，可在 `wall_corners` 逐角给 `id`、两墙 `members`、两个图载面交点 `face_points_mm`、证据 `ref`、容差 `tolerance_mm` 和方头顶点的位移上限 `max_shift_mm`。在副本中按墙面求交，轴线、方向和厚度均保留，重开后复量两个实际角点。仅用于共用同一端点的两段直墙，锁定墙、第三墙、柱或洞口干涉时应另核。

- [厚支墙与斜支墙练习](../scripts/examples/tee_joints.json)用 `wall_tees` 核对独立丁字口。`branch` 的 `end` 取 `start` 或 `end`，端点须落在通长 `host` 的轴线内部。指定 `id`、来源 `ref`、支墙两侧与主墙近面的两个交点 `face_points_mm`、许可误差 `tolerance_mm` 和方头顶点位移上限 `max_shift_mm`。求交后只在主墙内部收口，复查实际两侧交点和背面通线 `back_continuous`。缺依据时查看 `confirm_branch_return`，不擅自削去可能存在的挑出。柱、洞口、主墙端部及复合交接另核。

- 局部净距要注明所在断面。`clear_spans` 逐项给 `id`、唯一的房间种子号 `seed`、断面内点 `point`、非零方向向量 `direction`、图载净距 `value_mm`、允许偏差 `tolerance_mm` 和依据 `ref`。经过内点沿正反方向量到最近的实体墙面或柱面，按 `endpoints_mm` 和 `contacts` 复核。遇到临时封口、擦边、角点或站位不明确时列待核。四室例中，丙室在 Y=3150 处量至 KX 柱侧，净距为 2700 mm。此值只代表该断面，其他位置需另量。

独立复查仅适用于同一输入生成的平面及其受控副本。保留毫米单位、模型空间中的闭合直线多段线 `A-WALL` 和 `A-COLS`、门窗块 `A-DOOR` 和 `A-WINDOW`、文字层 `A-ANNO` 和 `A-NOTE`，以及构件标识。只检查模型空间实际引用的块。若块中另藏墙柱或额外门窗，顶层轮廓可能仍闭合，实际洞口却被挡住。遇到这种嵌套、循环引用、缺失块定义或已插入的外参时，先按报告中的块名和句柄核查。程序会中止逐间量测并返回待核，不会读取外部文件。仅在新副本中按原图核实和整理相关构件，保留门窗块与标识，再重新导出复查。未插入的块定义不参与验算。另加的图层、代理对象和外部参照要单独检查。

## 微缝和错角练习

[待核两室图](../scripts/examples/skew.json)中 W5 末点为 (3001, 3999)。[约束](../scripts/examples/constraints.json)给出墙西面 X=2950、墙厚来自输入的 100 mm，末端接 W3。此例最大位移 2 mm、转角上限 0.02°，复量净宽 2850 mm 和轴长 4000 mm。末点应到 (3000, 4000)。两个方向的偏差需合并计算端点位移。

```powershell
python -B -X utf8 scripts/wall_control.py --input scripts/examples/skew.json --output "$out/inspect"
python -B -X utf8 scripts/wall_control.py --input scripts/examples/skew.json --controls scripts/examples/constraints.json --output "$out/repair"
python -B -X utf8 scripts/cad_batch.py --input "$out/repair/candidate.json" --output "$out/fixed" --work "$out/fixed_work"
```

无约束时只诊断。`moves` 逐墙声明控制面、目标坐标、来源 `ref`、最大位移 `max_shift_mm` 和最大转角 `max_rotation_deg`。按需指定垂直接墙 `start_on`、`end_on`。`dimensions` 用 `from`、`to` 的墙号与基准，将改后坐标差和图载尺寸按显式容差复核。该坐标差不能代替跨过柱边的实际净距。需要核对指定位置净距时，在原平面数据中列出 `clear_spans`，纠偏副本与最终出图均复查。只允许改动有依据的练习或估算正交墙，保护 `source`、`locked=true` 和 `as_drawn`。冲突时查 `review.json`，不继续出图。`candidate_requires_export_check` 只表示副本可供导出复查。另核未录入的标注和上下层对应关系。

### 通长墙分段接头

[分段墙练习](../scripts/examples/segmented.json)和[控制值](../scripts/examples/segment_controls.json)对应上面纠偏命令的 `--input` 和 `--controls`。每次换用新的过程目录。例中南墙在 X=2400 处沿轴缺 1 mm，在 X=4400 处沿轴重叠 0.75 mm。东墙 Y=2000 处的上段锁定，下段收至图载接点。

- 在平面里用 `wall_splices` 指定 `id`、两个 `ends`（墙号与 `start` 或 `end`）、沿墙方向 `coord`、接点坐标 `value_mm`、原始两端点直线距离上限 `max_gap_mm` 和依据 `ref`。`signed_gap_mm` 正值为轴向缺口，负值为重叠。另看横向偏差 `offset_mm`。每个接头按自身图载坐标处理，逐墙在 `moves` 里控制位移和转角。未授权改变的另一端必须已在目标位置。
- 仅用于同厚、共线的两段正交墙。不要给同一端点再指定垂直接墙。构造缝、斜墙、错台、门窗、柱或多墙交接应另行判读，缺依据时不拼接。
- 合并后的轮廓无法显示原分段点。`model_axis_point_mm` 来自模型。回读图上以接点为中心，在沿墙总长等于墙厚的区段复查两侧通线 `faces_continuous` 和墙体连续 `solid_across_section`，另核图载尺寸和真实洞口。

## 平面扫描配准

```powershell
python -B -X utf8 scripts/calibrate_plan.py --input scripts/examples/plan_pixels.json --report "$out/registration.json"
```

[平面像素例](../scripts/examples/plan_pixels.json)标明图页 `source_id`、像素 Y 方向 `pixel_y` 和允许误差 `limit_mm`。用至少三个不共线的 `controls` 拟合，另用分布在图内的 `holdouts` 复核。检查拟合和独立留点误差，遇到镜像、局部变形或限值冲突按区域重核。`samples` 中的 X 位于控制范围外，应标记 `outside_control_hull` 且不给出坐标。范围内通过检验的点也只供估算。配准不修改任何 CAD 对象。
