# Карточки сверки реальных 3D STEP-эталонов holdout (R6.3.2)

> **Статус всех 4 эталонов:** `эталон не подтверждён` (до ручной проверки владельцем).
>
> Причина (п. 2.5 [13-cad-agentic-r0-r5-audit.md](./13-cad-agentic-r0-r5-audit.md)): эти 4 STEP-файла собраны параметрическими FreeCAD-скриптами (`backend/scripts/build_r4_real_holdout_truth.py`) по печатным размерам чертежей, но не были подтверждены человеком. Во всех отчётах бенчмарка (`cad_bench.py`, `cad_digitize_bench.py`) их IoU явно помечается как **`(эталон не подтверждён)`** до выставления `truth.step_confirmed = true` в `cad-dataset-out/digitization-bench/manifest.json`.

## Сводка 4 реальных STEP-эталонов

| ID | Класс | Габарит B-Rep (мм) | Объём (мм³) | Тел | Статус подтверждения |
| --- | --- | --- | --- | --- | --- |
| `4264de9f_p008` | sleeve | 70.00 × 64.66 × 64.66 мм (отсорт.: 64.66 × 64.66 × 70.00 мм) | 111046.4 | 1 | **эталон не подтверждён** |
| `4264de9f_p081` | housing | 92.00 × 56.00 × 42.00 мм (отсорт.: 42.00 × 56.00 × 92.00 мм) | 86550.3 | 1 | **эталон не подтверждён** |
| `c8d8313e_p006` | housing | 60.00 × 60.00 × 18.00 мм (отсорт.: 18.00 × 60.00 × 60.00 мм) | 18569.3 | 1 | **эталон не подтверждён** |
| `part_03_vtulka_gost` | sleeve | 24.00 × 27.41 × 24.00 мм (отсорт.: 24.00 × 24.00 × 27.41 мм) | 2235.2 | 1 | **эталон не подтверждён** |

---

## 1. `4264de9f_p008` — Втулка НГМГ.102007.000 (4264de9f_p008)

- **Статус:** **эталон не подтверждён**
- **Исходный лист:** `cad-dataset-out/real-web/sheets/4264de9f_p008.png` (2481×3509 px)
- **Эталонный STEP:** `cad-dataset-out/digitization-bench/assets/step/4264de9f_p008_truth.step` (скрипт построения: `backend/scripts/build_r4_real_holdout_truth.py`)
- **Габарит STEP (B-Rep):** 70.00 × 64.66 × 64.66 мм (отсорт.: 64.66 × 64.66 × 70.00 мм)
- **Габарит в манифесте (`bbox_mm`):** `[70.0, 56.0, 64.6632]`
- **Объём / число тел:** `111046.4 мм³`, `solids = 1`
- **Ключевые размеры листа (7):** `Total length L = 70 mm along X (x in [0, 70])`, `Left spigot M40x1.5: D=40, x in [0, 28], chamfer 1.6x45 at x=0, undercut A D=37.5 x in [24, 28]`, `Undercut A(4:1): D=37.5 (R=18.75), width 4 mm at x in [24, 28]`, `Hex body: S=56 across flats -> circumscribed R = 28 / cos(30 deg) = 32.3316 mm, x in [28, 70] (42 mm)`, `30 deg chamfers on both faces of hex from D=53 (R=26.5) to R_hex=32.3316:`, `dz = (r_hex - 26.5) * tan(30 deg) = 3.3669 mm`, `Inner bore: D=20 through [0, 34], M30x1.5 (nominal D=30) [34, 70], undercut B D=30.5 [34, 40], chamfer 1.6x45 at x=70`

### Исходный чертёж

![Исходный лист 4264de9f_p008](./assets/r6_3_step_truth/4264de9f_p008_sheet.png)

### Эталонное тело (3 изометрии + FRONT / TOP / SIDE со скрытыми линиями)

![6-панельный рендер STEP 4264de9f_p008](./assets/r6_3_step_truth/4264de9f_p008_panel.png)

### Решение владельца

- [ ] Подтверждён (`truth.step_confirmed = true` для `4264de9f_p008`)
- [ ] Требует правки STEP-скрипта (указать расхождение с чертежом)

---

## 2. `4264de9f_p081` — Проставина / корпус ступенчатый (4264de9f_p081)

- **Статус:** **эталон не подтверждён**
- **Исходный лист:** `cad-dataset-out/real-web/sheets/4264de9f_p081.png` (2481×3509 px)
- **Эталонный STEP:** `cad-dataset-out/digitization-bench/assets/step/4264de9f_p081_truth.step` (скрипт построения: `backend/scripts/build_r4_real_holdout_truth.py`)
- **Габарит STEP (B-Rep):** 92.00 × 56.00 × 42.00 мм (отсорт.: 42.00 × 56.00 × 92.00 мм)
- **Габарит в манифесте (`bbox_mm`):** `[92.0, 56.0, 42.0]`
- **Объём / число тел:** `86550.3 мм³`, `solids = 1`
- **Ключевые размеры листа (7):** `Total length L = 92 mm along X (x in [0, 92])`, `Shank D=30 from x=0 to x=33, neck/step 5 mm (x in [33, 38], D=26) -> total shank 38 mm`, `2x45 chamfer at x=0`, `Fork body: x in [38, 92] (length 54 mm), cylinder D=56 along X clipped by two flats 42 mm apart (z in [-21, 21])`, `Central fork slot: width 20 mm (z in [-10, 10]), depth 42 mm from right end (x in [50, 92])`, `2x D18 pin holes along Z at x = 92 - 25 = 67 mm`, `Shank cross-hole D10 along Z at x = 18 mm`

### Исходный чертёж

![Исходный лист 4264de9f_p081](./assets/r6_3_step_truth/4264de9f_p081_sheet.png)

### Эталонное тело (3 изометрии + FRONT / TOP / SIDE со скрытыми линиями)

![6-панельный рендер STEP 4264de9f_p081](./assets/r6_3_step_truth/4264de9f_p081_panel.png)

### Решение владельца

- [ ] Подтверждён (`truth.step_confirmed = true` для `4264de9f_p081`)
- [ ] Требует правки STEP-скрипта (указать расхождение с чертежом)

---

## 3. `c8d8313e_p006` — Корпус / фланец (c8d8313e_p006)

- **Статус:** **эталон не подтверждён**
- **Исходный лист:** `cad-dataset-out/real-web/sheets/c8d8313e_p006.png` (3309×2480 px)
- **Эталонный STEP:** `cad-dataset-out/digitization-bench/assets/step/c8d8313e_p006_truth.step` (скрипт построения: `backend/scripts/build_r4_real_holdout_truth.py`)
- **Габарит STEP (B-Rep):** 60.00 × 60.00 × 18.00 мм (отсорт.: 18.00 × 60.00 × 60.00 мм)
- **Габарит в манифесте (`bbox_mm`):** `[60.0, 60.0, 18.0]`
- **Объём / число тел:** `18569.3 мм³`, `solids = 1`
- **Ключевые размеры листа (8):** `Total height Z = 18 mm (z in [0, 18])`, `Bottom spigot D=36 from z=0 to z=2`, `Base circular flange D=60 from z=2 to z=8 (thickness 6 mm)`, `4 corner lugs D=12 (R=6) at (+-19, +-24), thickness 6+1 = 7 mm (z in [2, 9]), linked to flange`, `Top central boss D=32 from z=8 to z=18 (total height 18 mm)`, `1.5x45 outer chamfer on top boss at z=18`, `Inner stepped bore: M24 (D=24) through z in [0, 18], D=28 counterbore z in [0, 9], D=32 lower recess z in [0, 2]`, `4x D6 through holes at (+-19, +-24)`

### Исходный чертёж

![Исходный лист c8d8313e_p006](./assets/r6_3_step_truth/c8d8313e_p006_sheet.png)

### Эталонное тело (3 изометрии + FRONT / TOP / SIDE со скрытыми линиями)

![6-панельный рендер STEP c8d8313e_p006](./assets/r6_3_step_truth/c8d8313e_p006_panel.png)

### Решение владельца

- [ ] Подтверждён (`truth.step_confirmed = true` для `c8d8313e_p006`)
- [ ] Требует правки STEP-скрипта (указать расхождение с чертежом)

---

## 4. `part_03_vtulka_gost` — Втулка (ГОСТ, test-drawings/part_03_vtulka_gost.png)

- **Статус:** **эталон не подтверждён**
- **Исходный лист:** `test-drawings/part_03_vtulka_gost.png` (600×425 px)
- **Эталонный STEP:** `cad-dataset-out/digitization-bench/assets/step/part_03_vtulka_gost_truth.step` (скрипт построения: `backend/scripts/build_r4_real_holdout_truth.py`)
- **Габарит STEP (B-Rep):** 24.00 × 27.41 × 24.00 мм (отсорт.: 24.00 × 24.00 × 27.41 мм)
- **Габарит в манифесте (`bbox_mm`):** `[24.0, 27.4089, 24.0]`
- **Объём / число тел:** `2235.2 мм³`, `solids = 1`
- **Ключевые размеры листа (11):** `Ø16js7`, `Ø15`, `Ø13H7`, `Ø11`, `Ø29`, `Ø22±0,1`, `Ø2,5`, `24`, `4`, `2`, `6`

### Исходный чертёж

![Исходный лист part_03_vtulka_gost](./assets/r6_3_step_truth/part_03_vtulka_gost_sheet.png)

### Эталонное тело (3 изометрии + FRONT / TOP / SIDE со скрытыми линиями)

![6-панельный рендер STEP part_03_vtulka_gost](./assets/r6_3_step_truth/part_03_vtulka_gost_panel.png)

### Решение владельца

- [ ] Подтверждён (`truth.step_confirmed = true` для `part_03_vtulka_gost`)
- [ ] Требует правки STEP-скрипта (указать расхождение с чертежом)
