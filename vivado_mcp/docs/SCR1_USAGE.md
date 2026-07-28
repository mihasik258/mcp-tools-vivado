# SCR1 + Vivado 2019.1 — руководство по MCP-агенту

Практическое руководство к форку `vivado_mcp` для работы с проектом **Syntacore SCR1
branch-predictor** на плате **Nexys A7-100T** под **Vivado 2019.1**. Отдавайте этот файл
новым пользователям вместе с `README.md`.

Агент даёт ИИ-ассистенту (Claude Code и т.п.) прямой доступ к Vivado через один
постоянный TCL-процесс: сборка, тайминг, симуляция, и — главное для нас —
**захват аппаратного ILA с живой платы по JTAG**.

---

## 0. Что нужно до начала

- Linux-хост с установленным **Vivado 2019.1** (путь по умолчанию
  `/home/toast/Vivado/2019.1/bin/vivado` — поправьте под себя).
- Проект SCR1: `…/fpga-sdk-prj/nexys4ddr/scr1/nexys4ddr_scr1/nexys4ddr_scr1.xpr`.
- Для ILA — плата, подключённая по USB-JTAG, и запущенный `hw_server`
  (Vivado поднимает локальный на `localhost:3121`).
- Python 3.10+.

> **Почему форк, а не upstream:** на хосте с локалью `ru_RU.UTF-8` Vivado ломает
> `clk_wiz` (запятая как десятичный разделитель → `Invalid float value '100,000'`).
> Форк принудительно запускает Vivado с `LC_ALL=C`. Это главная причина существования форка.

---

## 1. Установка (изолированный venv)

```bash
python3 -m venv ~/.venvs/vivado-mcp
~/.venvs/vivado-mcp/bin/pip install mcp pexpect psutil
```

## 2. Конфиг MCP-клиента

Пример для Claude Code (`.mcp.json` в проекте или глобальный конфиг). **Поправьте пути
под своё окружение** (Vivado, `.xpr`, каталог форка):

```json
{
  "mcpServers": {
    "vivado": {
      "command": "/home/USER/.venvs/vivado-mcp/bin/python",
      "args": ["-m", "vivado_mcp"],
      "cwd": "/home/USER/scr1_sber",
      "env": {
        "VIVADO_MCP_PATH": "/home/USER/Vivado/2019.1/bin/vivado",
        "VIVADO_MCP_LC_ALL": "C",
        "SCR1_XPR": "/home/USER/scr1_sber/fpga-sdk-prj/nexys4ddr/scr1/nexys4ddr_scr1/nexys4ddr_scr1.xpr",
        "SCR1_ILA_DIR": "/home/USER/scr1_sber/fpga-sdk-prj/nexys4ddr/scr1/ila_captures",
        "SCR1_ILA_LTX": "/home/USER/scr1_sber/fpga-sdk-prj/nexys4ddr/scr1/nexys4ddr_scr1/nexys4ddr_scr1.runs/impl_1/nexys4ddr_scr1.ltx"
      }
    }
  }
}
```

- `cwd` **обязательно** = родитель каталога пакета `vivado_mcp/`, иначе `python -m
  vivado_mcp` не найдёт пакет.
- `VIVADO_MCP_LC_ALL=C` — не убирайте (см. п.0).

### Переменные окружения

| Переменная | Назначение |
|---|---|
| `VIVADO_MCP_PATH` | путь к `vivado` (иначе — из PATH) |
| `VIVADO_MCP_LC_ALL` | локаль Vivado (`C`; пусто = отключить фикс) |
| `SCR1_XPR` | `.xpr` для `open_scr1_project` |
| `SCR1_ILA_DIR` | куда сохранять захваты (по умолчанию `ila_captures/`) |
| `SCR1_ILA_LTX` | файл щупов `.ltx` для ILA |

---

## 3. Инструменты, специфичные для SCR1 (добавлены форком)

| Инструмент | Что делает |
|---|---|
| `open_scr1_project` | открыть проект SCR1 (по `SCR1_XPR`) |
| `add_core_source` | добавить `.sv/.svh` в проект (напоминает поправить `nexys4ddr_scr1.tcl` для сборки с нуля) |
| `bpred_report` | тайминг (WNS/WHS) + утилизация + slack по путям BHT (`*i_bht*`) и критическому пути CPU-клока — для сравнения версии предсказателя с базой |
| `capture_ila` | снять `u_ila_0` с платы по JTAG в `.ila`(+`.csv`/`.vcd`) с таймштампом |

Плюс все базовые инструменты upstream: `start_session`, `run_synthesis`,
`run_implementation`, `generate_bitstream`, `get_timing_summary`, `run_tcl`, симуляция и т.д.
(полный список — в `README.md`).

---

## 4. Рабочий процесс A — оценка изменения предсказателя

1. «Открой проект SCR1» → `open_scr1_project`.
2. Правка RTL предсказателя (`scr1/src/pipeline/…`). Новый файл — через `add_core_source`.
3. «Синтез» → `run_synthesis`; «имплементация» → `run_implementation`.
4. «Дай bpred_report» → тайминг BHT + критический путь, сравнить с базой.
5. Для платы — `generate_bitstream`, запечь загрузчик (см. п.6), прошить.

---

## 5. Рабочий процесс B — захват ILA трафика TCM (полный рецепт)

Это самый тонкий сценарий; ниже — проверенная последовательность. TCM у SCR1
**внутри ядра**, на внешних `axi_*`-шинах его нет — нужны внутренние щупы.

### 5.1 RTL: пометить внутренние неты TCM
В `scr1/src/top/scr1_top_axi.sv` добавить `(* mark_debug="true" *)` к сигналам
интерфейса роутер↔TCM: `tcm_dmem_req/req_ack/cmd/width/addr/wdata` и
`tcm_imem_req/req_ack/addr/rdata`. Требует **пере-синтеза** (mark_debug сохраняет неты).

### 5.2 Debug-XDC: один файл, всё верно
Скриптовый `constrs/nexys4ddr_scr1_debug.xdc`. Имена нетов брать из синтезированного
дизайна: `get_nets -hierarchical -filter {MARK_DEBUG}` после `open_run synth_1`
(внешние `axi_*` — на верхнем уровне; `tcm_*` — под `i_scr1/`). Файл обязан содержать:
- `create_debug_core u_ila_0 ila`, `C_DATA_DEPTH 4096`, **`C_ADV_TRIGGER false`**
  (НЕ копируйте `C_ADV_TRIGGER true`/`ALL_PROBE_SAME_MU` из GUI-xdc);
- все probe с правильными нетами; клок ILA — `i_soc/clk_wiz_0/inst/clk_out1`;
- **блок dbg_hub** (иначе ILA виден по JTAG, но снимает 0 сэмплов):
  ```
  set_property C_CLK_INPUT_FREQ_HZ 300000000 [get_debug_cores dbg_hub]
  set_property C_ENABLE_CLK_DIVIDER false     [get_debug_cores dbg_hub]
  set_property C_USER_SCAN_CHAIN 1            [get_debug_cores dbg_hub]
  connect_debug_port dbg_hub/clk [get_nets cpu_clk]
  ```

### 5.3 Гигиена констрейнтов
В `constrs_1` — **ровно ОДИН** debug-xdc. Старый GUI-xdc
(`.srcs/constrs_2/new/…debug.xdc`) удалить: `remove_files`. Свой добавить с
`USED_IN_SYNTHESIS false` / `USED_IN_IMPLEMENTATION true`. Проверка:
`get_files -of [get_filesets constrs_1] *debug*.xdc` → один файл.

### 5.4 Сборка + ГЕЙТ по числу probe
`reset_run impl_1` → `run_implementation` → `generate_bitstream`. **До прошивки**
проверить:
```bash
grep -oE "probe[0-9]+" impl_1/nexys4ddr_scr1.ltx | sort -u | wc -l   # == нужное число
ls -l impl_1/nexys4ddr_scr1.ltx                                       # ~85 КБ для 34 probe; ~31 КБ = сломано (10)
```

### 5.5 Запечь загрузчик (точная форма!)
```tcl
cd /home/USER/scr1_sber/fpga-sdk-prj/nexys4ddr/scr1/nexys4ddr_scr1
source "../mem_update.tcl"
```
→ `impl_1/nexys4ddr_scr1_new.bit`. **updatemem/программирование идут в фоне дольше,
чем отвечает MCP-инструмент** — не считайте шаг проваленным по быстрому пустому
ответу; сверяйте `mtime` файла и `session_status.is_running`.

### 5.6 Прошить запечённый бит + `.ltx`, снять захват
Прошить `_new.bit` + `.ltx`, `refresh_hw_device`. Проверить в железе:
`llength [get_hw_probes -of_objects [get_hw_ilas hw_ila_1]]`.

---

## 6. КРИТИЧЕСКИЕ грабли (читать обязательно)

1. **Липкие условия триггера.** `TRIGGER_COMPARE_VALUE` **сохраняется между армами** и
   комбинируется по `AND` **по ВСЕМ** щупам. Оставшееся `==1` от прошлого теста делает
   условие невыполнимым, и ILA вечно висит в `WAITING FOR TRIGGER`. **Перед каждым
   армом сбрасывайте все щупы в don't-care:**
   ```tcl
   foreach p [get_hw_probes -of_objects $ila] {
     set w [get_property WIDTH $p]
     catch {set_property TRIGGER_COMPARE_VALUE eq${w}'h[string repeat X $w] $p}
   }
   set_property TRIGGER_COMPARE_VALUE eq1'b1 [get_hw_probes <нужный> -of_objects $ila]
   ```

2. **Судить о срабатывании — только по `STATUS.CORE_STATUS`**
   (`WAITING FOR TRIGGER` / `POST-TRIGGER CAPTURE` / `FULL`), а НЕ по успеху
   `upload_hw_ila_data`: upload всегда «успешен» и отдаёт что есть в буфере — часто
   устаревший до-триггерный снимок.

3. **Проверка живости ILA:** `run_hw_ila -trigger_now $ila` → должно быть 4096
   сэмплов. Не проверяйте условным триггером на **голом** (не запечённом) бите: у него
   ядро в сбросе (нет загрузчика), шина молчит, и это неотличимо от мёртвого ILA.

4. **`run_tcl` прячет ошибки TCL** и возвращает success даже если строка упала.
   Оборачивайте каждый `set_property`/`get_hw_probes` в свой `catch` и пишите статус в
   файл с `flush` после каждой строки — иначе одна упавшая строка тихо гасит остаток
   скрипта, а вы видите пустой лог.

5. **Краш MCP-сессии откатывает проект.** Правки филсетов/констрейнтов держатся
   в памяти и **не сохранены в `.xpr`**; после падения/рестарта сессии проект
   возвращается к последнему сохранённому виду (часто — со старым GUI-xdc). После
   любого рестарта **перепроверяйте конфиг констрейнтов** до сборки.

6. **`LC_ALL=C` обязателен** на ru-локали (см. п.0).

7. **Одна плата — один хозяин JTAG.** MCP-сессия и GUI Hardware Manager не могут
   держать target одновременно (ошибка «same host name is already connected»).
   Освободите одну сторону: `close_hw_target; disconnect_hw_server`.

---

## 7. Быстрая диагностика

| Симптом | Причина / что делать |
|---|---|
| ILA виден, но 0 сэмплов всегда | нет блока dbg_hub в xdc (5.2) или голый бит (сброс) — проверить `-trigger_now` |
| `.ltx` на 10 probe вместо 34 | два debug-xdc / `axi_*` без mark_debug оптимизировались — гигиена 5.3 + чистый ре-синтез |
| Вечно `WAITING FOR TRIGGER` | липкие условия на других щупах (грабли №1) |
| `Invalid float value '100,000'` | локаль — `VIVADO_MCP_LC_ALL=C` |
| Шаг «молча не сработал» | фоновая команда ещё идёт — `session_status.is_running` + mtime (грабли №4/5.5) |
| GUI не подключается к плате | JTAG держит MCP — `disconnect_hw_server` (грабли №7) |
| После сборки старая конфигурация | сессия падала, проект откатился — перепроверить констрейнты (грабли №5) |

---

## 8. Пример завершённого результата

Захват исполнения теста Dhrystone из TCM с 34-probe ILA:
`ila_captures/tcm_exec_final.ila` (+ разбор в `tcm_exec_final_REPORT.md`). Показывает
старт по `g f0000200`, развёрнутый пролог записи, плотный цикл инициализации и
**обратный `bne`, предсказанный взятым 777/777 без пузыря** — наглядная работа
статического BTFN-предсказателя на реальном коде.
