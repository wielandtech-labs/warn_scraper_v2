import {
  createSortedRowModel,
  flexRender,
  rowSortingFeature,
  sortFn_alphanumeric,
  sortFn_datetime,
  sortFn_text,
  tableFeatures,
  useTable,
  type CellData,
  type ColumnDef,
  type RowData,
  type SortingState,
  type TableFeatures,
} from "@tanstack/react-table";
import { useState, type ReactNode } from "react";

declare module "@tanstack/react-table" {
  // eslint-disable-next-line @typescript-eslint/no-unused-vars
  interface ColumnMeta<TFeatures extends TableFeatures, TData extends RowData, TValue extends CellData = CellData> {
    /** Right-align header and cells -- for numeric columns. */
    align?: "right";
  }
}

// v9 registers features explicitly. The three sortFns are the ones the default
// `sortFn: "auto"` picks by name (v8 bundled them); numbers use the built-in
// basic comparator.
const features = tableFeatures({
  rowSortingFeature,
  sortedRowModel: createSortedRowModel(),
  sortFns: {
    alphanumeric: sortFn_alphanumeric,
    datetime: sortFn_datetime,
    text: sortFn_text,
  },
});

/** Column definition for a DataTable over rows of type T. */
export type DataTableColumnDef<T extends RowData> = ColumnDef<typeof features, T, unknown>;

interface DataTableProps<T extends RowData> {
  data: T[];
  columns: DataTableColumnDef<T>[];
  emptyMessage?: string;
  /** Optional recovery action rendered under the empty message (e.g. clear filters). */
  emptyAction?: ReactNode;
  /** Server-side sort control. When provided, the client-side sorted row model is bypassed. */
  sortBy?: string;
  sortDir?: "asc" | "desc";
  onSortChange?: (colId: string, dir: "asc" | "desc") => void;
  /** The order `data` already arrives in, shown as the initial client-side sort. */
  defaultSort?: { id: string; desc: boolean };
}

export function DataTable<T extends RowData>({
  data,
  columns,
  emptyMessage = "No results.",
  emptyAction,
  sortBy,
  sortDir,
  onSortChange,
  defaultSort,
}: DataTableProps<T>) {
  const isServer = Boolean(onSortChange);

  // Client-side sort state — only used when onSortChange is not provided.
  const [localSorting, setLocalSorting] = useState<SortingState>(
    defaultSort ? [defaultSort] : [],
  );

  const sorting: SortingState = isServer
    ? sortBy
      ? [{ id: sortBy, desc: sortDir === "desc" }]
      : []
    : localSorting;

  const table = useTable({
    features,
    data,
    columns,
    state: { sorting },
    onSortingChange: isServer ? undefined : setLocalSorting,
    manualSorting: isServer,
  });

  if (data.length === 0) {
    return (
      <div className="card text-center text-sm text-slate-500 dark:text-slate-400">
        <p>{emptyMessage}</p>
        {emptyAction && <div className="mt-3">{emptyAction}</div>}
      </div>
    );
  }

  // Apply a sort regardless of mode — used by the mobile control, which has no
  // column headers to click.
  const applySort = (id: string, dir: "asc" | "desc") => {
    if (isServer) onSortChange!(id, dir);
    else setLocalSorting([{ id, desc: dir === "desc" }]);
  };

  // Columns offered in the mobile sort control: those with a plain-string header
  // (used as the option label) that the active mode allows sorting on.
  const sortableCols = table.getAllLeafColumns().filter((col) => {
    if (typeof col.columnDef.header !== "string") return false;
    return isServer ? col.columnDef.enableSorting !== false : col.getCanSort();
  });
  const activeId = isServer ? sortBy ?? "" : sorting[0]?.id ?? "";
  const activeDir: "asc" | "desc" = isServer
    ? sortDir ?? "desc"
    : sorting[0]?.desc
      ? "desc"
      : "asc";

  return (
    <>
      {sortableCols.length > 0 && (
        <div className="mb-2 flex items-center gap-2 sm:hidden">
          <span className="text-xs font-medium uppercase tracking-wide text-slate-500 dark:text-slate-400">
            Sort
          </span>
          <select
            className="rounded-md border border-slate-300 px-2 py-1.5 text-sm dark:border-slate-700 dark:bg-slate-900"
            value={activeId || sortableCols[0]?.id || ""}
            onChange={(e) => applySort(e.target.value, activeDir)}
          >
            {sortableCols.map((col) => (
              <option key={col.id} value={col.id}>
                {col.columnDef.header as string}
              </option>
            ))}
          </select>
          <button
            type="button"
            className="btn-secondary"
            aria-label={activeDir === "desc" ? "Sort descending" : "Sort ascending"}
            onClick={() =>
              applySort(
                activeId || sortableCols[0]!.id,
                activeDir === "desc" ? "asc" : "desc",
              )
            }
          >
            {activeDir === "desc" ? "▼" : "▲"}
          </button>
        </div>
      )}
      <div className="overflow-x-auto rounded-xl border border-slate-200 bg-white dark:border-slate-800 dark:bg-slate-900">
        <table className="data-table w-full text-sm">
        <thead className="border-b border-slate-200 bg-slate-50/70 text-left text-[0.7rem] uppercase tracking-[0.1em] text-slate-500 dark:border-slate-800 dark:bg-slate-950 dark:text-slate-400">
          {table.getHeaderGroups().map((hg) => (
            <tr key={hg.id}>
              {hg.headers.map((h) => {
                // getCanSort() requires an accessor, which display columns
                // (id + cell only, e.g. the companies Status column) lack —
                // in server mode the server decides what's sortable, so only
                // an explicit enableSorting: false opts a column out.
                const canSort = isServer
                  ? h.column.columnDef.enableSorting !== false
                  : h.column.getCanSort();
                const sorted: false | "asc" | "desc" = isServer
                  ? sortBy === h.column.id && sortDir
                    ? sortDir
                    : false
                  : h.column.getIsSorted();
                const sortLabel = flexRender(h.column.columnDef.header, h.getContext());
                const right = h.column.columnDef.meta?.align === "right";
                return (
                  <th
                    key={h.id}
                    aria-sort={
                      sorted === "asc"
                        ? "ascending"
                        : sorted === "desc"
                          ? "descending"
                          : undefined
                    }
                    className={`font-semibold ${canSort ? "" : "px-3 py-2.5"} ${right ? "text-right" : ""}`}
                  >
                    {canSort ? (
                      // A real <button> so keyboard users can reach and toggle the sort.
                      <button
                        type="button"
                        className={`w-full select-none px-3 py-2.5 font-semibold uppercase tracking-[0.1em] hover:text-slate-900 dark:hover:text-slate-100 ${right ? "text-right" : "text-left"}`}
                        onClick={
                          isServer
                            ? () => {
                                const id = h.column.id;
                                onSortChange!(
                                  id,
                                  sortBy === id && sortDir === "desc" ? "asc" : "desc",
                                );
                              }
                            : h.column.getToggleSortingHandler()
                        }
                      >
                        {sortLabel}
                        {sorted === "asc" && " ▲"}
                        {sorted === "desc" && " ▼"}
                      </button>
                    ) : (
                      sortLabel
                    )}
                  </th>
                );
              })}
            </tr>
          ))}
        </thead>
        <tbody className="divide-y divide-slate-100 dark:divide-slate-800">
          {table.getRowModel().rows.map((row) => (
            <tr key={row.id} className="transition-colors hover:bg-slate-50 dark:hover:bg-slate-800/50">
              {row.getAllCells().map((cell) => (
                <td
                  key={cell.id}
                  className={`px-3 py-2.5 align-middle ${cell.column.columnDef.meta?.align === "right" ? "text-right" : ""}`}
                  data-label={
                    typeof cell.column.columnDef.header === "string"
                      ? cell.column.columnDef.header
                      : ""
                  }
                >
                  {flexRender(cell.column.columnDef.cell, cell.getContext())}
                </td>
              ))}
            </tr>
          ))}
        </tbody>
        </table>
      </div>
    </>
  );
}
