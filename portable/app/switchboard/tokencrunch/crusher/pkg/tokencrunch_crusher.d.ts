/* tslint:disable */
/* eslint-disable */

/**
 * Crush one JSON document string with EXACTLY the configuration the
 * Android app runs, and return a JSON string of
 * `{compressed, strategy, was_modified}`.
 *
 * Configuration parity (app_engine.py `_safe_crusher` -> Python
 * `SmartCrusher(config=SmartCrusherConfig(lossless_only=True),
 * ccr_config=CCRConfig(enabled=False, inject_retrieval_marker=False))`):
 * the Python shim copies its dataclass defaults into the Rust config
 * and flips two fields for this call shape — `lossless_only = true`,
 * and `enable_ccr_marker = ccr.enabled && ccr.inject_retrieval_marker`
 * = false. Every other field keeps the Rust `Default`, which upstream
 * maintains identical to the Python dataclass defaults.
 * `SmartCrusher::new` is the same constructor the Python default path
 * uses (compaction on, csv-schema format).
 *
 * The Python layer's pre-step (`normalize_concatenated_json`) is
 * pipeline glue owned by the JS pipeline layer, not reproduced here;
 * the spike corpus feeds single documents, as the app hands them to
 * the crusher after that step.
 */
export function crush(content: string): string;

export type InitInput = RequestInfo | URL | Response | BufferSource | WebAssembly.Module;

export interface InitOutput {
    readonly memory: WebAssembly.Memory;
    readonly crush: (a: number, b: number, c: number) => void;
    readonly __wbindgen_externrefs: WebAssembly.Table;
    readonly __wbindgen_add_to_stack_pointer: (a: number) => number;
    readonly __wbindgen_export: (a: number, b: number) => number;
    readonly __wbindgen_export2: (a: number, b: number, c: number, d: number) => number;
    readonly __wbindgen_export3: (a: number, b: number, c: number) => void;
    readonly __wbindgen_start: () => void;
}

export type SyncInitInput = BufferSource | WebAssembly.Module;

/**
 * Instantiates the given `module`, which can either be bytes or
 * a precompiled `WebAssembly.Module`.
 *
 * @param {{ module: SyncInitInput }} module - Passing `SyncInitInput` directly is deprecated.
 *
 * @returns {InitOutput}
 */
export function initSync(module: { module: SyncInitInput } | SyncInitInput): InitOutput;

/**
 * If `module_or_path` is {RequestInfo} or {URL}, makes a request and
 * for everything else, calls `WebAssembly.instantiate` directly.
 *
 * @param {{ module_or_path: InitInput | Promise<InitInput> }} module_or_path - Passing `InitInput` directly is deprecated.
 *
 * @returns {Promise<InitOutput>}
 */
export default function __wbg_init (module_or_path?: { module_or_path: InitInput | Promise<InitInput> } | InitInput | Promise<InitInput>): Promise<InitOutput>;
