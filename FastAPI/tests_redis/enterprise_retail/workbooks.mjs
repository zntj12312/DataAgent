// Serialize raw fixture matrices without adding summary rows or changing field types.
import { readFile, mkdir } from "node:fs/promises";
import { createRequire } from "node:module";
import { basename, dirname, join } from "node:path";
import { pathToFileURL } from "node:url";

const [input, target] = process.argv.slice(2);
if (!input || !target) throw new Error("Usage: node workbooks.mjs workbooks.json output_dir");
const require = createRequire(import.meta.url);
const library = require.resolve("@oai/artifact-tool", {
  paths: [dirname(process.execPath), import.meta.dirname],
});
const { SpreadsheetFile, Workbook } = await import(pathToFileURL(library).href);
const books = JSON.parse(await readFile(input, "utf8"));
await mkdir(target, { recursive: true });

function writeSheet(workbook, name, rows) {
  const columns = rows[0].length;
  const widths = Array(columns).fill(12);
  for (const row of rows) {
    if (row.length !== columns) throw new Error(`Ragged matrix: ${name}`);
    row.forEach((value, col) => {
      const units = String(value ?? "").replace(/[^\x00-\x7f]/gu, "xx").length;
      widths[col] = Math.max(widths[col], units + 5);
    });
  }
  const sheet = workbook.worksheets.add(name);
  sheet.showGridLines = false;
  const body = sheet.getRangeByIndexes(0, 0, rows.length, columns);
  body.values = rows;
  body.format.font = { name: "Helvetica Neue", size: 10, color: "#233B50" };
  body.format.rowHeight = 14;
  body.format.verticalAlignment = "center";
  widths.forEach((width, col) => {
    sheet.getCell(0, col).format.columnWidth = width;
  });
  const header = sheet.getRangeByIndexes(0, 0, 1, columns);
  header.format.fill = "#F2F2F2";
  header.format.font.bold = true;
  header.format.horizontalAlignment = "center";
  if (rows.length > 25) sheet.freezePanes.freezeRows(1);
}

for (const [file, sheets] of Object.entries(books)) {
  if (file !== basename(file) || !file.endsWith(".xlsx")) throw new Error("Expected an XLSX basename");
  const workbook = Workbook.create();
  for (const [name, rows] of Object.entries(sheets)) writeSheet(workbook, name, rows);
  workbook.recalculate();
  const exported = await SpreadsheetFile.exportXlsx(workbook);
  await exported.save(join(target, file));
}
