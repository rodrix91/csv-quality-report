# Reading Spanish and Latin American exports

Spreadsheet and ERP exports from Spanish- and Portuguese-speaking countries rarely look like the CSV files most tools expect: semicolons instead of commas, `1.234,56` instead of `1234.56`, `05/10/2026` meaning 5 October, `VERDADERO` instead of `true`, `s/d` for a missing value, `Gs. 50.000` in an amount column. Without the right options, those columns are reported as `string` and their ranges, means and type checks are lost.

csv-quality-report never guesses these conventions: each one is turned on with an explicit option, so a report never silently reinterprets a file. This guide shows which options to combine for each kind of export, using the files of the [end-to-end corpus](../../tests/corpus/README.md). Every command and output below is run by the test suite (`tests/test_guide.py`), so they match the current version exactly; `python scripts/update_guide.py` regenerates them.

## Which option for which problem

| What the export looks like | Option |
|---|---|
| `;`, tab or `\|` between fields | `--delimiter auto` (or the character) |
| A first line `sep=;` (Excel) | `--delimiter auto` follows it |
| Title lines before the header (report name, period, issue date), exit code 6 or 7 | `--skip-lines N` (the error message suggests `N`) |
| A footer after the data (a totals row, `Cantidad de registros: 7`, a generated-by line), exit code 6 or 7, or a total that shows up as the maximum | `--skip-footer N` (the error message suggests `N`; count a totals row too) |
| Every line, or only the header, ends with the separator (`A1;Yerba;3;`), exit code 6 or 7, or a column with no name, 100% missing | `--trailing-delimiter` (the error message suggests it) |
| Accents broken, `UnicodeDecodeError`, exit code 4 | `--encoding cp1252` (Excel on Windows) or `latin-1` |
| Exit code 4 and `the file starts with a UTF-16 byte order mark` (Excel's "Texto Unicode", some ERP and database exports) | `--encoding utf-16`; these files are usually tab-separated, so add `--delimiter auto` |
| `10,5` | `--decimal-comma` |
| `1.234,56` or `1 234,56` | `--decimal-comma --thousands dot` (or `space`) |
| `05/10/2026`, `5/10/2026 14:30`, `10/5/2026 2:30 PM` | `--date-order dmy` (or `mdy`, `ymd`) |
| `05-oct-2026`, `05-oct.-2026 14:30`, `30-set-2026` (Excel's `dd-mmm-aaaa`) | `--date-order dmy --month-names` |
| `VERDADERO`/`FALSO`, `Sí`/`No`, `S`/`N` | `--bool-words verdadero,falso --bool-words sí,no` |
| `s/d`, `N/A`, `-` for missing values | `--na s/d,N/A,-` |
| The same missing marker in several cases (`s/d`, `S/D`, `S/d`) | `--na s/d --na-ignore-case` |
| `$ 1.234,56`, `Gs. 50.000`, `12,5 kg`, `15 %` | `--number-affix '$' --number-affix Gs. ...` |
| `(1.234,56)` or `1.234,56-` for negatives | `--accounting-negatives` |
| A column that mixes currencies or units | `--max-affixes NAME=1` (with `--number-affix`) |
| An invoice number or tracking code that repeats in rows that differ elsewhere | `--unique Factura` (add `--max-missing-column Factura=0` to also require it) |
| A status, currency or unit column that gained a value the consumers do not handle (`Devuelto`, a hand-typed `usd`) | `--allowed-values "Estado=Entregado,En tránsito,Pendiente"` |
| A product, customer or warehouse code that is not in the master the ERP exports (a SKU typed with the letter O for a zero, `PRD-1O25`; a product discontinued in the master but still sold at a branch; `prd-2210` in lowercase): its format is valid, so `--pattern` passes it and a join against the master silently drops the row | `--allowed-values-file SKU=maestro_productos.txt` (one code per line, UTF-8; a comma or a leading `#` is part of the code) |
| A branch, carrier or province typed by hand in several ways (`ANDREANI` and `Andreani`, `Cordoba` and `Córdoba`, a double or non-breaking space), which splits one value into several groups | `--consistent-values Transportista` |
| A consolidated export where one branch, warehouse or carrier did not upload (the file is well formed and only a few rows shorter) | `--require-values "Sucursal=La Paz,El Alto,Cochabamba,Santa Cruz,Sucre,Tarija"` |
| A tax id, postal code or tracking code written in another format (`20300000049` without dashes, a postal code cut to `C1425`) | `--pattern 'CUIT=\d{2}-\d{8}-\d'` |
| Barcodes, tax ids or tracking numbers that went through a spreadsheet, which saved every number of 12 or more digits in scientific notation (`7,702E+12`, `2,40012E+11`) and kept only the digits of the mantissa | `--forbid-scientific EAN`, `--forbid-scientific Guía` (fails and lists the values; export those columns as text) |
| Names or cities garbled by a step that read the UTF-8 file in the wrong encoding and saved it again (`JosÃ©` for `José`, `LeÃ³n` for `León`, `Mart�nez` with a lost letter); the file reads without errors | `--forbid-mojibake Cliente`, `--forbid-mojibake Ciudad` (fails and shows what each value probably was; fix the step that converted the file) |
| Dates pasted from another workbook or saved from a column formatted as a number, which a spreadsheet writes as serial numbers (`46328` for `02/11/2026`, `46329,4270833333` for `03/11/2026 10:15`); the column is read as text or as integers | `--forbid-date-serial "Fecha despacho"` (fails and shows the date each serial probably was; format the column as a date before exporting) |
| Fields typed by customers or copied from web forms that a spreadsheet would run as formulas when someone opens the export: a payment-phishing `=HYPERLINK(...)` in a comment (CSV injection), a phone in international format (`+56 9 8765 4321`), a handle such as `@almacen.lucia` | `--forbid-formula Comentario`, `--forbid-formula Teléfono` (fails and lists the values; signed amounts such as `-$ 12.990` pass when read with the file's `--decimal-comma`, `--thousands` and `--number-affix`) |
| Product, warehouse or location codes exported from a fixed-width field and padded with spaces (`MAT-0001  `), or pasted from a web page with a non-breaking space (`\u00a0B-03-01`): the report compares them stripped, but a `VLOOKUP` or a join against the product master misses those rows | `--forbid-untrimmed Código`, `--forbid-untrimmed Ubicación` (fails and lists the cells as read; trim the columns before exporting) |
| Codes of a fixed number of digits that start with zeros and went through a spreadsheet, which saved them as numbers without their zeros (DANE municipality codes `5001` for `05001`, postal codes `6600` for `06600`, product codes `123` for `000123`); a join against the master table misses those rows | `--forbid-lost-zeros "Código DANE=5"`, `--forbid-lost-zeros "Código postal=6"` (fails and shows what each code probably was; export the column as text) |
| Amounts or weights with more decimal places than the column has, written by a job that computed them in floating point (`2,0999999999999996` for `0,7 * 3`) or saved a computed net amount or VAT without rounding (`13436,974789915967` in a column of whole pesos); an invoicing or ERP import rejects or rounds those rows | `--max-decimals Neto=0`, `--max-decimals "Peso kg=3"` (read with the file's `--decimal-comma`, `--thousands` and `--number-affix`; trailing zeros do not count) |
| A tax id or barcode with a mistyped or swapped digit, which keeps its format but not its check digit, or a barcode that Excel turned into `7,79123E+12` | `--check-digit CUIT=cuit`, `--check-digit EAN=gtin` (also `rut`, `cpf`, `cnpj`, `nit`, `ruc`, `ruc-py`, `rut-uy`, `nif-es`) |
| An invoice line or document identified by several columns (branch, invoice, line) that appears twice | `--unique-key Sucursal,Factura,Línea` |
| A row whose columns contradict each other while each one is valid on its own (a delivery before its dispatch, more units delivered than ordered) | `--column-order "Fecha despacho<=Fecha entrega" --column-order "Entregado<=Pedido"` (add hand-typed texts such as `pendiente` to `--na`, or they fail as values that cannot be compared) |
| A column filled only for some statuses that is empty on a row that has that status (a delivered parcel without its delivery date or receiver, a return without its reason), which a `--max-missing-column` percentage cannot catch while other rows are still pending | `--require-when "Fecha entrega" Estado=Entregado --require-when "Motivo devolución" Estado=Devuelto` |
| An amount that no longer adds up with the others of its row while each one is a valid number (a subtotal with two digits swapped, a total recomputed by hand, a discount that a step dropped) | `--column-sum "Subtotal=Importe total,-ICE,-Exentas" --column-sum "Importe base=Subtotal,-Descuentos"` (add `--sum-tolerance 0,01` when each column was rounded to cents on its own) |
| An export whose columns or types changed since last time | `--baseline yesterday.json --fail-on-schema-change` |
| A quantity that started carrying decimals (`12,5` kilos) or a date that gained a time, which consumers handle | `--fail-on-schema-change --allow-type-change Cantidad=int:float --allow-type-change date:datetime` |
| A column added or dropped on purpose (an ERP upgrade adds `Unidad`, lots move to another export), which consumers handle | `--fail-on-schema-change --allow-added-column Unidad --allow-removed-column Lote` |
| An export that arrived with only its header (an ERP job that failed half-way) | `--min-rows 1` (or the fewest rows a normal day has) |
| An export that arrived truncated, or a column that came back much emptier than last time | `--baseline yesterday.json --max-row-drop 10 --max-missing-increase 20` |
| An export that ran twice into the same file, a join that fans out or a lost date filter (the same columns, many more rows) | `--baseline yesterday.json --max-row-growth 20` |
| Values that all moved by a factor while the columns, types and rows stayed the same (weights now in grams, amounts in cents, a thousands separator read as a decimal mark) | `--baseline yesterday.json --max-mean-change "Peso kg=50" --max-mean-change Importe=30` |
| An export that is well formed but stale (the ERP job stopped, last week's file was copied again) | `--max-age Despacho=2d --utc-offset=-04:00` (the offset the export writes its times in) |
| A sale, dispatch or payment dated after the run (day and month swapped by a sheet with a US locale, `11/12/2026` for 12 November; a typo in the year), which `--max-age` counts as fresh | `--max-ahead "Fecha venta=0" --utc-offset=-04:00` (a date counts from the start of its day; leave planning columns such as a promised delivery date out) |
| A comparison with a baseline that stopped being refreshed (an expired cache, a job that kept reading an old report) | `--record-time` on every run, `--baseline yesterday.json --max-baseline-age 36h` on the next |
| Impossible values: negative weights, dates in 1900 | `--range Peso=0:` or `--range Fecha=2026-01-01:2026-12-31` |
| Times outside the period or shift | `--range Despacho=2026-01-01:2026-01-31` or `--range Despacho=2026-01-05T06:00:2026-01-05T22:00` |
| A wide export where only some columns matter | `--columns Remito,Despacho` |
| Very long text fields (descriptions, JSON) | `--max-field-size N` |

When a column still comes out as `string`, look at its `type_hint` (the `Mostly typed:` line in Markdown): it names the type that fits most cells and the values that block it, written exactly as they are in the file.

## A Spanish Excel export

Excel on Windows in Spanish saves "CSV (delimitado por comas)" in cp1252, with `;` separators, decimal commas and dot thousands separators. This file also uses `s/d` for missing values and has a duplicate row.

```console
$ python -m csv_quality_report tests/corpus/es_excel_cp1252.csv --encoding cp1252 --delimiter auto --decimal-comma --thousands dot --na s/d
```

```markdown
# CSV quality report: tests/corpus/es_excel_cp1252.csv

- Rows analyzed: 6
- Columns: 6
- Delimiter: semicolon (detected)
- Also counted as missing: `s/d`
- Encoding: cp1252
- Thousands separator: dot
- Duplicate rows: 1
- Untrimmed values: Cliente (1), Ciudad (1)

| Column | Type | Missing | Missing % | Distinct | Min | Max | Mean | Top 3 values |
|---|---|---|---|---|---|---|---|---|
| Fecha | date | 0 | 0.0 | 4 | 2026-01-05 | 2026-01-08 |  | 2026-01-06 (3), 2026-01-05 (1), 2026-01-07 (1) |
| Cliente | string | 0 | 0.0 | 3 |  |  |  | Comercial Peñaflor (3), Distribuidora Núñez (2), Importadora Güemes (1) |
| Ciudad | string | 0 | 0.0 | 3 |  |  |  | Asunción (3), São Paulo (2), Tarija (1) |
| Importe | float | 1 | 16.7 | 4 | 450.0 | 12345678.9 | 2469870.0 | 987,5 (2), 1.234,56 (1), 12.345.678,9 (1) |
| Unidades | int | 1 | 16.7 | 4 | 7 | 2000000 | 400255.0 | 35 (2), 1.200 (1), 2.000.000 (1) |
| Estado | string | 0 | 0.0 | 3 |  |  |  | entregado (3), en tránsito (2), demorado (1) |
```

`Importe` is a `float` with a real range and mean only because `--decimal-comma` and `--thousands dot` were given together; without `--thousands`, `1.234,56` would stay text.

## Excel's `sep=` line

Some tools write `sep=;` as the first line so that Excel opens the file with the right separator. With `--delimiter auto` the line is skipped and its separator is used; with a different delimiter the tool stops with exit code 7 instead of producing a one-column report.

```console
$ python -m csv_quality_report tests/corpus/excel_sep_hint.csv --encoding cp1252 --delimiter auto --decimal-comma --thousands dot --date-order dmy
```

```markdown
# CSV quality report: tests/corpus/excel_sep_hint.csv

- Rows analyzed: 6
- Columns: 5
- Delimiter: semicolon (declared by a sep= line)
- Encoding: cp1252
- Thousands separator: dot
- Date order: day/month/year
- Duplicate rows: 0

| Column | Type | Missing | Missing % | Distinct | Min | Max | Mean | Top 3 values |
|---|---|---|---|---|---|---|---|---|
| Depósito | string | 0 | 0.0 | 3 |  |  |  | Depósito Central (2), Sucursal Tarija (2), Sucursal Asunción (2) |
| SKU | string | 0 | 0.0 | 4 |  |  |  | A-100 (3), A-101 (1), B-200 (1) |
| Stock | int | 0 | 0.0 | 6 | 0 | 2040 | 615.833 | 1.250 (1), 80 (1), 310 (1) |
| Costo unitario | float | 0 | 0.0 | 5 | 7.25 | 1020.0 | 201.692 | 12,50 (2), 7,25 (1), 145,00 (1) |
| Última revisión | date | 0 | 0.0 | 3 | 2026-03-02 | 2026-03-09 |  | 02/03/2026 (2), 05/03/2026 (2), 09/03/2026 (2) |
```

## Title lines before the header

ERP reports saved as CSV often start with a few lines for people: the report name, the period and when it was issued, then a blank line and only then the header. Without help, the first title becomes a one-column header. With `--delimiter auto` detection fails (exit code 7), and with `--delimiter ";"` the real header fails as a ragged row (exit code 6); both messages say how many lines to skip:

`error: cannot detect the delimiter: no separator gives the same number of fields on every line; pass it explicitly with --delimiter; if the file starts with 3 title lines before the header, skip them with --skip-lines 3`

`--skip-lines N` skips the first `N` lines as text, before anything is parsed, so the titles may hold any character. The count includes the blank line, although blank lines are skipped anyway (here `3` and `4` give the same columns and values). Error line numbers still count from the first line of the file, so they match what an editor shows.

```console
$ python -m csv_quality_report tests/corpus/erp_sales_titles.csv --encoding cp1252 --delimiter auto --skip-lines 4 --decimal-comma --thousands dot --date-order dmy --na s/d
```

```markdown
# CSV quality report: tests/corpus/erp_sales_titles.csv

- Rows analyzed: 7
- Columns: 6
- Delimiter: semicolon (detected)
- Skipped lines: 4 (before the header)
- Also counted as missing: `s/d`
- Encoding: cp1252
- Thousands separator: dot
- Date order: day/month/year
- Duplicate rows: 0

| Column | Type | Missing | Missing % | Distinct | Min | Max | Mean | Top 3 values |
|---|---|---|---|---|---|---|---|---|
| Sucursal | string | 0 | 0.0 | 3 |  |  |  | Centro (3), Norte (2), Sur (2) |
| Fecha | date | 0 | 0.0 | 6 | 2026-10-01 | 2026-10-21 |  | 02/10/2026 (2), 01/10/2026 (1), 05/10/2026 (1) |
| Comprobante | string | 0 | 0.0 | 7 |  |  |  | A-0001-00012345 (1), A-0001-00012346 (1), B-0002-00000871 (1) |
| Cliente | string | 1 | 14.3 | 4 |  |  |  | Ferretería López (2), Almacén Don José (2), Distribuidora Ñandú (1) |
| Importe | float | 1 | 14.3 | 6 | 450.0 | 98765.0 | 20660.1 | 1.234,56 (1), 98.765,00 (1), 12.500,00 (1) |
| Moneda | string | 0 | 0.0 | 2 |  |  |  | ARS (6), USD (1) |
```

The `Skipped lines` line records that the report did not start at the first line of the file. A `sep=` first line is still recognized and is not counted in `N`.

## A footer after the data

The same reports often end with lines for people too: a totals row, the number of records, who or what generated the file. The corpus has a warehouse's dispatch notes for a week, with two title lines and this footer after the seven dispatches:

```text
R-0001-00004518;24/10/2026;Agropecuaria Los Álamos;Pendiente;142,25

Total despachado;;;;2.345,60
Cantidad de remitos: 7
Generado por el sistema de gestión el 24/10/2026 18:30
```

The last two lines have one field, so with `--delimiter auto` detection fails (exit code 7), and with `--delimiter ";"` the record count fails as a ragged row (exit code 6). Both messages say how many records to drop:

`error: row at line 14 has 1 fields, expected 5 (from the header); if this record and the 1 after it are a footer, skip both with --skip-footer 2 (add one for each totals row above them)`

The totals row has the header's width, so no error points at it: it would be read as an eighth dispatch, whose 2.345,60 kilos become the column's maximum and fail a `--range Kilos=0:1500` that the real dispatches meet. Count it in `N`. `--skip-footer N` drops the last `N` records, after the header; blank lines are not records, so the blank line above the total is not counted, and the dropped records are never checked for their width. The file is still read once, holding only `N` rows at a time.

```console
$ python -m csv_quality_report tests/corpus/erp_dispatch_footer.csv --encoding cp1252 --delimiter auto --skip-lines 3 --skip-footer 3 --decimal-comma --thousands dot --date-order dmy --range Kilos=0:1500
```

```markdown
# CSV quality report: tests/corpus/erp_dispatch_footer.csv

- Rows analyzed: 7
- Columns: 5
- Delimiter: semicolon (detected)
- Skipped lines: 3 (before the header)
- Skipped footer: 3 records (after the data)
- Encoding: cp1252
- Thousands separator: dot
- Date order: day/month/year
- Duplicate rows: 0

| Column | Type | Missing | Missing % | Distinct | Min | Max | Mean | Top 3 values |
|---|---|---|---|---|---|---|---|---|
| Remito | string | 0 | 0.0 | 7 |  |  |  | R-0001-00004512 (1), R-0001-00004513 (1), R-0001-00004514 (1) |
| Fecha | date | 0 | 0.0 | 5 | 2026-10-20 | 2026-10-24 |  | 20/10/2026 (2), 22/10/2026 (2), 21/10/2026 (1) |
| Cliente | string | 0 | 0.0 | 5 |  |  |  | Ferretería del Sur S.R.L. (2), Agropecuaria Los Álamos (2), Distribuidora Ñandú (1) |
| Estado | string | 0 | 0.0 | 3 |  |  |  | Entregado (3), En tránsito (2), Pendiente (2) |
| Kilos | float | 0 | 0.0 | 7 | 45.6 | 1020.0 | 335.086 | 312,5 (1), 1.020,0 (1), 87,25 (1) |

## Checks: passed (0 of 1 failed)

- pass: column 'Kilos' is within 0..1500 (min 45.6, max 1020)
```

The `Skipped footer` line records that the report did not end at the last line of the file, next to `Skipped lines` for the titles.

## Lines that end with a delimiter

Many point-of-sale and ERP exports write the separator after every field, the last one included. The corpus has a day of sales of a Uruguayan chain whose data lines end with a semicolon while the header does not:

```text
Ticket;Fecha;Sucursal;Producto;Cantidad;Importe;Descuento
T-000981;02/11/2026;Montevideo Centro;Yerba mate 1 kg;2;389,00;;
T-000982;02/11/2026;Montevideo Centro;"Galletitas surtidas; caja 400 g";1;145,50;10,00;
```

Each row then has an eighth, empty field, so with `--delimiter ";"` the first one fails as a ragged row (exit code 6), and with `--delimiter auto` detection fails (exit code 7). Both messages suggest the option:

`error: row at line 2 has 8 fields, expected 7 (from the header); if the lines end with a delimiter, read them with --trailing-delimiter`

Cutting the last character of each line with `sed` would also cut the product names that hold a quoted semicolon, and a header that ends with the separator too gives a column with no name, 100% missing. `--trailing-delimiter` drops an empty last header field and the empty extra field of a row that has exactly one field more than the header, and nothing else: a row with an extra value, or two extra fields, still fails. The empty `Descuento` before the trailing semicolon of the first row stays a missing value.

```console
$ python -m csv_quality_report tests/corpus/uy_pos_sales_trailing.csv --delimiter auto --trailing-delimiter --decimal-comma --thousands dot --date-order dmy --require-type Importe=float
```

```markdown
# CSV quality report: tests/corpus/uy_pos_sales_trailing.csv

- Rows analyzed: 8
- Columns: 7
- Delimiter: semicolon (detected)
- Trailing delimiter: dropped from 8 rows
- Thousands separator: dot
- Date order: day/month/year
- Duplicate rows: 0

| Column | Type | Missing | Missing % | Distinct | Min | Max | Mean | Top 3 values |
|---|---|---|---|---|---|---|---|---|
| Ticket | string | 0 | 0.0 | 8 |  |  |  | T-000981 (1), T-000982 (1), T-000983 (1) |
| Fecha | date | 0 | 0.0 | 3 | 2026-11-02 | 2026-11-04 |  | 02/11/2026 (3), 03/11/2026 (3), 04/11/2026 (2) |
| Sucursal | string | 0 | 0.0 | 4 |  |  |  | Montevideo Centro (3), Pocitos (2), Salto (2) |
| Producto | string | 0 | 0.0 | 8 |  |  |  | Yerba mate 1 kg (1), Galletitas surtidas; caja 400 g (1), Aceite de girasol 900 ml (1) |
| Cantidad | int | 0 | 0.0 | 5 | 1 | 5 | 2.5 | 2 (3), 1 (2), 3 (1) |
| Importe | float | 0 | 0.0 | 8 | 145.5 | 1120.0 | 361.062 | 389,00 (1), 145,50 (1), 297,00 (1) |
| Descuento | float | 5 | 62.5 | 3 | 10.0 | 56.0 | 28.6 | 10,00 (1), 56,00 (1), 19,80 (1) |

## Checks: passed (0 of 1 failed)

- pass: column 'Importe' is float, as required (float)
```

The `Trailing delimiter` line says what was dropped: the header's last field, when it ended with the separator, and the number of rows.

## Day-first dates and times

`02/01/2026` is 2 January in an ERP configured for Spanish. `--date-order dmy` reads it so, also with a time (`02/01/2026 8:15`), and ISO values in the same column keep working. The range is reported in ISO 8601, which is unambiguous. An impossible date such as `30/02/2026` keeps the column as text and is named, and `--require-type` fails with that value in the message.

```console
$ python -m csv_quality_report tests/corpus/erp_day_first.csv --delimiter auto --decimal-comma --thousands dot --na s/d --date-order dmy --require-type Vencimiento=date
```

```markdown
# CSV quality report: tests/corpus/erp_day_first.csv

- Rows analyzed: 12
- Columns: 5
- Delimiter: semicolon (detected)
- Also counted as missing: `s/d`
- Thousands separator: dot
- Date order: day/month/year
- Duplicate rows: 0
- Mostly typed: Vencimiento is date except 1 value ("30/02/2026")

| Column | Type | Missing | Missing % | Distinct | Min | Max | Mean | Top 3 values |
|---|---|---|---|---|---|---|---|---|
| Remito | string | 0 | 0.0 | 12 |  |  |  | R-0001 (1), R-0002 (1), R-0003 (1) |
| Emisión | date | 0 | 0.0 | 11 | 2026-01-02 | 2026-02-14 |  | 02/01/2026 (2), 5/1/2026 (1), 12/01/2026 (1) |
| Despacho | datetime | 1 | 8.3 | 11 | 2026-01-02 08:15 | 2026-02-14 15:55 |  | 02/01/2026 8:15 (1), 02/01/2026 16:40 (1), 05/01/2026 9:05 (1) |
| Vencimiento | string | 0 | 0.0 | 11 |  |  |  | 01/02/2026 (2), 04/02/2026 (1), 11/02/2026 (1) |
| Peso kg | float | 1 | 8.3 | 11 | 75.25 | 3400.0 | 1202.45 | 1.250,5 (1), 980 (1), 2.100 (1) |

## Checks: FAILED (1 of 1 failed)

- FAIL: column 'Vencimiento' is string, expected date (1 value does not fit: "30/02/2026")
```

### Month names: `05-oct-2026`

Excel's `dd-mmm-aaaa` date format writes the month as a word, and how depends on the locale and the version: `oct` or `oct.`, `sep`, `sept` or, in Peru and Uruguay, `set`, in any case, or the full `octubre`. Add `--month-names` to `--date-order` to read them; Spanish and English names are both understood, so no language needs to be chosen. The separators, the four-digit year and the optional time follow `--date-order`, and a word that is not a month keeps the column as text.

```console
$ python -m csv_quality_report tests/corpus/excel_es_month_names.csv --delimiter auto --decimal-comma --thousands dot --na s/d --date-order dmy --month-names --require-type "Fecha pedido=date"
```

```markdown
# CSV quality report: tests/corpus/excel_es_month_names.csv

- Rows analyzed: 5
- Columns: 4
- Delimiter: semicolon (detected)
- Also counted as missing: `s/d`
- Thousands separator: dot
- Date order: day/month/year
- Month names: Spanish and English, e.g. 05-oct-2026
- Duplicate rows: 0

| Column | Type | Missing | Missing % | Distinct | Min | Max | Mean | Top 3 values |
|---|---|---|---|---|---|---|---|---|
| Pedido | int | 0 | 0.0 | 5 | 1001 | 1005 | 1003.0 | 1001 (1), 1002 (1), 1003 (1) |
| Fecha pedido | date | 0 | 0.0 | 5 | 2026-09-28 | 2026-10-05 |  | 28-sep-2026 (1), 30-Sep-2026 (1), 01-oct-2026 (1) |
| Entrega | datetime | 1 | 20.0 | 4 | 2026-09-30 09:15 | 2026-10-07 11:00 |  | 30-set.-2026 9:15 (1), 02-oct.-2026 14:30 (1), 05-oct.-2026 2:45 p. m. (1) |
| Importe | float | 0 | 0.0 | 5 | 415.2 | 2310.75 | 1212.29 | 1.250,00 (1), 980,50 (1), 2.310,75 (1) |

## Checks: passed (0 of 1 failed)

- pass: column 'Fecha pedido' is date, as required (date)
```

## `VERDADERO`/`FALSO` and `Sí`/`No`

Excel in Spanish writes logical values as `VERDADERO` and `FALSO`; many systems export flags as `Sí`/`No`. Name the words, in any case; `true`/`false` always count. One shipment is marked `Pendiente`, which keeps `Enviado` as text; the `Mostly typed` line names it, so it can be fixed at the source or added with `--na`.

```console
$ python -m csv_quality_report tests/corpus/excel_es_booleans.csv --delimiter auto --decimal-comma --thousands dot --date-order dmy --bool-words verdadero,falso --bool-words sí,no
```

```markdown
# CSV quality report: tests/corpus/excel_es_booleans.csv

- Rows analyzed: 12
- Columns: 5
- Delimiter: semicolon (detected)
- Thousands separator: dot
- Date order: day/month/year
- Boolean words (true/false): `verdadero`/`falso`, `sí`/`no`
- Duplicate rows: 0
- Mostly typed: Enviado is bool except 1 value ("Pendiente")

| Column | Type | Missing | Missing % | Distinct | Min | Max | Mean | Top 3 values |
|---|---|---|---|---|---|---|---|---|
| Pedido | string | 0 | 0.0 | 12 |  |  |  | P-101 (1), P-102 (1), P-103 (1) |
| Pagado | bool | 0 | 0.0 | 2 |  |  |  | VERDADERO (7), FALSO (5) |
| Enviado | string | 0 | 0.0 | 5 |  |  |  | Sí (6), No (3), SÍ (1) |
| Fecha | date | 0 | 0.0 | 11 | 2026-03-03 | 2026-03-17 |  | 03/03/2026 (2), 04/03/2026 (1), 05/03/2026 (1) |
| Total | float | 0 | 0.0 | 12 | 58.0 | 12800.0 | 1694.88 | 1.234,56 (1), 89,9 (1), 2.450 (1) |
```

## Currency symbols, units and mixed currencies

Invoices often write the currency or the unit next to each number. `--number-affix` removes the given texts, but only when a number remains, and reports per column how many cells had each one. Here the amounts mix guaraníes and dollars and one weight is in pounds, so their means are meaningless; `--max-affixes` turns that into a failed check (exit code 8) that a pipeline can stop on.

```console
$ python -m csv_quality_report tests/corpus/py_invoices_affixes.csv --delimiter auto --decimal-comma --thousands dot --na s/d --number-affix Gs. --number-affix 'US$' --number-affix kg --number-affix lb --number-affix % --max-affixes Monto=1 --max-affixes Peso=1
```

```markdown
# CSV quality report: tests/corpus/py_invoices_affixes.csv

- Rows analyzed: 8
- Columns: 4
- Delimiter: semicolon (detected)
- Also counted as missing: `s/d`
- Thousands separator: dot
- Duplicate rows: 0
- Number affixes: Monto (`Gs.` 6, `US$` 2); Peso (`kg` 6, `lb` 1); Descuento (`%` 7)

| Column | Type | Missing | Missing % | Distinct | Min | Max | Mean | Top 3 values |
|---|---|---|---|---|---|---|---|---|
| Factura | string | 0 | 0.0 | 8 |  |  |  | 001-0001 (1), 001-0002 (1), 001-0003 (1) |
| Monto | float | 0 | 0.0 | 8 | 25.5 | 2400000.0 | 534443.0 | Gs. 150.000 (1), Gs. 1.250.000 (1), US$ 25,50 (1) |
| Peso | float | 1 | 12.5 | 7 | 3.0 | 1200.0 | 304.179 | 12,5 kg (1), 800 kg (1), 3 lb (1) |
| Descuento | string | 0 | 0.0 | 5 |  |  |  | 10 % (2), 0 % (2), 5 % (2) |

## Checks: FAILED (2 of 2 failed)

- FAIL: column 'Monto' mixes 2 number affixes: "Gs." in 6 cells, "US$" in 2 cells (limit 1)
- FAIL: column 'Peso' mixes 2 number affixes: "kg" in 6 cells, "lb" in 1 cell (limit 1)
```

## Accounting negatives

Excel's accounting format writes negatives in parentheses and SAP writes a trailing minus. With `--accounting-negatives` both are read as negative numbers; in this trial balance, debits minus credits equal the sum of the balances, which only works out with the signs read correctly.

```console
$ python -m csv_quality_report tests/corpus/erp_balances_sap.csv --delimiter auto --decimal-comma --thousands dot --accounting-negatives
```

```markdown
# CSV quality report: tests/corpus/erp_balances_sap.csv

- Rows analyzed: 8
- Columns: 5
- Delimiter: semicolon (detected)
- Thousands separator: dot
- Accounting negatives: (5) and 5- read as -5
- Duplicate rows: 0

| Column | Type | Missing | Missing % | Distinct | Min | Max | Mean | Top 3 values |
|---|---|---|---|---|---|---|---|---|
| Cuenta | int | 0 | 0.0 | 8 | 1101 | 5301 | 3263.75 | 1101 (1), 1102 (1), 2101 (1) |
| Descripción | string | 0 | 0.0 | 8 |  |  |  | Caja (1), Bancos (1), Proveedores (1) |
| Debe | float | 0 | 0.0 | 6 | 0.0 | 250340.75 | 56341.4 | 0,00 (3), 12.500,00 (1), 250.340,75 (1) |
| Haber | float | 0 | 0.0 | 7 | 0.0 | 310000.0 | 50967.1 | 0,00 (2), 1.200,00 (1), 84.300,50 (1) |
| Saldo | float | 0 | 0.0 | 8 | -310000.0 | 249140.75 | 5374.38 | 12.500,00 (1), 249.140,75 (1), 84.300,50- (1) |
```

## In a pipeline

A daily job usually checks a few columns of a wide export, not all of them. Suppose the day-first ERP export above should hold only January dispatches. This job profiles only the delivery note, the dispatch time and the weight with `--columns`, and checks that every dispatch falls in January and no weight is negative or above a truck's load. Date bounds on a date-time column compare calendar days, so `2026-01-31` admits a dispatch at 23:59 that day. The file also holds February dispatches, so the job fails with exit code 8 and says which range was broken:

```console
$ python -m csv_quality_report tests/corpus/erp_day_first.csv --delimiter auto --decimal-comma --thousands dot --na s/d --date-order dmy --columns Remito,Despacho,'Peso kg' --range Despacho=2026-01-01:2026-01-31 --range 'Peso kg=0:5000'
```

```markdown
# CSV quality report: tests/corpus/erp_day_first.csv

- Rows analyzed: 12
- Columns: 3 of 5 (selected)
- Delimiter: semicolon (detected)
- Also counted as missing: `s/d`
- Thousands separator: dot
- Date order: day/month/year
- Duplicate rows: 0

| Column | Type | Missing | Missing % | Distinct | Min | Max | Mean | Top 3 values |
|---|---|---|---|---|---|---|---|---|
| Remito | string | 0 | 0.0 | 12 |  |  |  | R-0001 (1), R-0002 (1), R-0003 (1) |
| Despacho | datetime | 1 | 8.3 | 11 | 2026-01-02 08:15 | 2026-02-14 15:55 |  | 02/01/2026 8:15 (1), 02/01/2026 16:40 (1), 05/01/2026 9:05 (1) |
| Peso kg | float | 1 | 8.3 | 11 | 75.25 | 3400.0 | 1202.45 | 1.250,5 (1), 980 (1), 2.100 (1) |

## Checks: FAILED (1 of 2 failed)

- FAIL: column 'Despacho' has values outside 2026-01-01..2026-01-31 (min 2026-01-02 08:15, max 2026-02-14 15:55)
- pass: column 'Peso kg' is within 0..5000 (min 75.25, max 3400)
```

Date-times with a UTC offset (`2026-01-05T08:15-03:00`) are compared as instants, and their bounds need an offset too: a time without one could be in any zone, so the check fails and asks for one instead of guessing.

The same options work in the [GitHub Action](../../README.md#use-as-a-github-action) through its `args` input, and from Python as keyword arguments of `profile_file` (`decimal_comma=True`, `thousands="."`, `date_order="dmy"`, `bool_words=(("sí", "no"),)`, `number_affixes=("$",)`, `accounting_negatives=True`, `columns=("Remito", "Despacho")`), with the gates as arguments of `evaluate` (`column_ranges={"Despacho": (date(2026, 1, 1), date(2026, 1, 31))}`). Add `--json-output report.json` to keep the full report next to the Markdown summary.

## Is the export up to date?

An export can be well formed and still old: the ERP job stopped, or the copy step picked up last week's file again. `--max-age` checks how old the newest value of a date or date-time column is when the job runs. ERP exports write local times without a UTC offset, and the tool never guesses one, so give the offset the export writes its times in with `--utc-offset` (written with `=` when negative, as `--utc-offset=-04:00` for La Paz; otherwise `-04:00` is read as an option). A date counts until the end of its day.

Suppose the day-first ERP export above is checked on the evening of 17 February, at 23:55 UTC (fixed here with `SOURCE_DATE_EPOCH`; a real job uses the clock). The job requires a dispatch in the last two days and an issued note in the last three:

```console
$ SOURCE_DATE_EPOCH=1771372500 python -m csv_quality_report tests/corpus/erp_day_first.csv --delimiter auto --decimal-comma --thousands dot --na s/d --date-order dmy --columns Remito,Emisión,Despacho --max-age Despacho=2d --max-age Emisión=3d --utc-offset=-04:00
```

```markdown
# CSV quality report: tests/corpus/erp_day_first.csv

- Rows analyzed: 12
- Columns: 3 of 5 (selected)
- Delimiter: semicolon (detected)
- Also counted as missing: `s/d`
- Thousands separator: dot
- Date order: day/month/year
- Duplicate rows: 0

| Column | Type | Missing | Missing % | Distinct | Min | Max | Mean | Top 3 values |
|---|---|---|---|---|---|---|---|---|
| Remito | string | 0 | 0.0 | 12 |  |  |  | R-0001 (1), R-0002 (1), R-0003 (1) |
| Emisión | date | 0 | 0.0 | 11 | 2026-01-02 | 2026-02-14 |  | 02/01/2026 (2), 5/1/2026 (1), 12/01/2026 (1) |
| Despacho | datetime | 1 | 8.3 | 11 | 2026-01-02 08:15 | 2026-02-14 15:55 |  | 02/01/2026 8:15 (1), 02/01/2026 16:40 (1), 05/01/2026 9:05 (1) |

## Checks: FAILED (1 of 2 failed)

- FAIL: column 'Despacho' is stale: its newest value 2026-02-14 15:55 is 3 days 4 hours old (limit 2 days)
- pass: column 'Emisión' is fresh: its newest value 2026-02-14 is 2 days 19 hours 55 minutes old (limit 3 days)
```

The last dispatch, at 15:55 on 14 February (19:55 UTC), is 3 days 4 hours old, so the job fails with exit code 8. The last note was issued on 14 February, a day that lasts until 04:00 UTC on the 15th at `-04:00`, so it is 2 days 19 hours 55 minutes old and within its limit. Without `--utc-offset` both checks fail and say how to give the offset. Times written with an offset (`2026-02-14T15:55-04:00`) are compared as they are.

## Comparing with last week's export

A scheduled export is best checked against the previous one: the same columns, the same types, about as many rows. The corpus has the weekly stock counts of a distributor's three warehouses. The first count, of 5 and 6 October, was profiled with `--record-time` on a fixed clock (22:00 UTC on 5 October), so its report, [`tests/corpus/expected/stock_counts_week1_stamped.json`](../../tests/corpus/expected/stock_counts_week1_stamped.json), carries `"generated_at": "2026-10-05T22:00:00Z"` and serves as the baseline. A week later the count gained two bulk products, with quantities in kilos (`12,5`) and lot codes like `L-0042`, and the count dates gained a time.

The weekly job compares the new count with the baseline. It accepts the two widenings its consumers handle (a quantity with decimals, `int:float`, and dates with a time, `date:datetime`) and fails on any other schema change. It also fails when the baseline is more than 8 days old, which catches a job that kept comparing with an old report. The guide runs the job on a fixed clock with [`SOURCE_DATE_EPOCH`](https://reproducible-builds.org/specs/source-date-epoch/), here 12:00 UTC on 12 October; a real job leaves it unset and uses the system clock:

```console
$ SOURCE_DATE_EPOCH=1791806400 python -m csv_quality_report tests/corpus/stock_counts_week2.csv --delimiter auto --decimal-comma --baseline tests/corpus/expected/stock_counts_week1_stamped.json --fail-on-schema-change --allow-type-change Cantidad=int:float --allow-type-change date:datetime --max-baseline-age 8d
```

```markdown
# CSV quality report: tests/corpus/stock_counts_week2.csv

- Rows analyzed: 10
- Columns: 5
- Delimiter: semicolon (detected)
- Duplicate rows: 0

| Column | Type | Missing | Missing % | Distinct | Min | Max | Mean | Top 3 values |
|---|---|---|---|---|---|---|---|---|
| Depósito | string | 0 | 0.0 | 3 |  |  |  | CEN (4), NOR (3), SUR (3) |
| SKU | string | 0 | 0.0 | 7 |  |  |  | ARZ-1KG (2), ACE-900 (2), YER-500 (2) |
| Lote | string | 0 | 0.0 | 7 |  |  |  | 4102 (2), 4107 (2), 4110 (2) |
| Cantidad | float | 0 | 0.0 | 10 | 3.75 | 295.0 | 85.625 | 118 (1), 40 (1), 295 (1) |
| Fecha conteo | datetime | 0 | 0.0 | 10 | 2026-10-12 08:10 | 2026-10-13 09:30 |  | 2026-10-12 08:10 (1), 2026-10-12 08:25 (1), 2026-10-12 08:40 (1) |

## Changes since baseline

- Baseline: report of `tests/corpus/stock_counts_week1.csv`
- Baseline generated: 2026-10-05T22:00:00Z
- Rows: 8 -> 10
- Type changes: Lote int -> string; Cantidad int -> float; Fecha conteo date -> datetime

## Checks: FAILED (1 of 2 failed)

- FAIL: 1 schema change since the baseline: 'Lote' int -> string (allowed: 'Cantidad' int -> float; 'Fecha conteo' date -> datetime)
- pass: the baseline is 6 days 14 hours old (generated 2026-10-05T22:00:00Z; limit 8 days)
```

The baseline is fresh, but the lot codes are now text (`L-0042` next to `4102`), which the consumers did not expect, so the job fails with exit code 8. The comparison lists every type change, the allowed ones included, and shows when the baseline was generated.

If the job keeps reading the same baseline (because the step that refreshes it stopped running, or a cache returned an old copy), the next week's run fails on the age of the baseline as well, even though the data did not change. Here the same comparison runs on 19 October:

```console
$ SOURCE_DATE_EPOCH=1792411200 python -m csv_quality_report tests/corpus/stock_counts_week2.csv --delimiter auto --decimal-comma --baseline tests/corpus/expected/stock_counts_week1_stamped.json --fail-on-schema-change --allow-type-change Cantidad=int:float --allow-type-change date:datetime --max-baseline-age 8d
```

```markdown
# CSV quality report: tests/corpus/stock_counts_week2.csv

- Rows analyzed: 10
- Columns: 5
- Delimiter: semicolon (detected)
- Duplicate rows: 0

| Column | Type | Missing | Missing % | Distinct | Min | Max | Mean | Top 3 values |
|---|---|---|---|---|---|---|---|---|
| Depósito | string | 0 | 0.0 | 3 |  |  |  | CEN (4), NOR (3), SUR (3) |
| SKU | string | 0 | 0.0 | 7 |  |  |  | ARZ-1KG (2), ACE-900 (2), YER-500 (2) |
| Lote | string | 0 | 0.0 | 7 |  |  |  | 4102 (2), 4107 (2), 4110 (2) |
| Cantidad | float | 0 | 0.0 | 10 | 3.75 | 295.0 | 85.625 | 118 (1), 40 (1), 295 (1) |
| Fecha conteo | datetime | 0 | 0.0 | 10 | 2026-10-12 08:10 | 2026-10-13 09:30 |  | 2026-10-12 08:10 (1), 2026-10-12 08:25 (1), 2026-10-12 08:40 (1) |

## Changes since baseline

- Baseline: report of `tests/corpus/stock_counts_week1.csv`
- Baseline generated: 2026-10-05T22:00:00Z
- Rows: 8 -> 10
- Type changes: Lote int -> string; Cantidad int -> float; Fecha conteo date -> datetime

## Checks: FAILED (2 of 2 failed)

- FAIL: 1 schema change since the baseline: 'Lote' int -> string (allowed: 'Cantidad' int -> float; 'Fecha conteo' date -> datetime)
- FAIL: the baseline is 13 days 14 hours old (generated 2026-10-05T22:00:00Z; limit 8 days)
```

The age comes from the baseline's `generated_at`, never from the file's modification time, which a download, a copy or a checkout changes. A baseline written without `--record-time` has no age, so the check fails and says how to stamp it.

In a job, each run writes its own stamped report and keeps it as the next baseline only when every check passed, so a bad export never becomes the reference. `--json-output` cannot write over the `--baseline` file, so the report goes next to it and is moved:

```sh
python -m csv_quality_report conteo.csv --delimiter auto --decimal-comma \
  --baseline reports/last.json --fail-on-schema-change \
  --allow-type-change Cantidad=int:float --allow-type-change date:datetime \
  --max-baseline-age 8d --record-time --json-output reports/new.json \
  && mv reports/new.json reports/last.json
```

The first run has no baseline yet: write it once with `--record-time --json-output reports/last.json`. In the [GitHub Action](../../README.md#use-as-a-github-action), the `baseline`, `baseline-args` and `report-path` inputs do the same, and `if-baseline-missing: skip` lets the first run pass without a baseline.
