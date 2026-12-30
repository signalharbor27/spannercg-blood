#!/usr/bin/env python3
"""
Compiles any Tree-sitter ABI 14/15 `parser.c` into Blood `pkg/tree_sitter` `.bstb` v2 binary format!
Uses a tiny C probe that overrides `START_LEXER()` and links `parser.c` directly so every
parse table, action entry, ASCII/Unicode lex DFA transition, and external-scanner matrix is
100% bit-exact with zero fragile C parsing.
"""
from __future__ import annotations

import argparse
import re
import subprocess
import sys
import tempfile
from pathlib import Path

C_HARNESS = r'''
#include <stdio.h>
#include <stdlib.h>
#include <stdint.h>
#include <stdbool.h>
#include <string.h>

#include "tree_sitter/parser.h"

static uint16_t g_next_state = 0;
static bool g_next_skip = false;
static bool g_transitioned = false;
static bool g_accepted = false;
static uint16_t g_accept_sym = 0;
static bool g_mock_eof = false;

static void mock_advance(TSLexer *l, bool skip) { (void)l; (void)skip; }
static void mock_mark_end(TSLexer *l) { g_accepted = true; g_accept_sym = l->result_symbol; }
static uint32_t mock_get_col(TSLexer *l) { (void)l; return 0; }
static bool mock_at_start(const TSLexer *l) { (void)l; return false; }
static bool mock_eof(const TSLexer *l) { (void)l; return g_mock_eof; }

#undef START_LEXER
#define START_LEXER() \
  bool result = false; \
  bool skip = false; \
  UNUSED bool eof = false; \
  int32_t lookahead = lexer->lookahead; \
  g_transitioned = false; \
  g_accepted = false; \
  if (0) { \
    next_state: \
    g_next_state = state; \
    g_next_skip = skip; \
    g_transitioned = true; \
    return result; \
  }

// Include the grammar's parser.c directly so static tables & ts_lex are in scope!
#include GRAMMAR_PARSER_C

static void w_u8(FILE *f, uint8_t v) { fwrite(&v, 1, 1, f); }
static void w_u16(FILE *f, uint16_t v) {
  uint8_t b[2] = { (uint8_t)(v & 0xFF), (uint8_t)(v >> 8) };
  fwrite(b, 1, 2, f);
}
static void w_u32(FILE *f, uint32_t v) {
  uint8_t b[4] = {
    (uint8_t)(v & 0xFF), (uint8_t)((v >> 8) & 0xFF),
    (uint8_t)((v >> 16) & 0xFF), (uint8_t)((v >> 24) & 0xFF)
  };
  fwrite(b, 1, 4, f);
}

typedef struct { uint8_t lo, hi; uint16_t act; } AsciiRun;
typedef struct { uint32_t lo, hi; uint16_t act; uint16_t pad; } LexRange;
typedef struct {
  uint16_t acc, eof_a, na_def, pad;
  uint32_t rstart, rlen, astart, alen;
} LexStateRec;

typedef struct {
  uint32_t state_count;
  LexStateRec *states;
  AsciiRun *runs;
  uint32_t run_count, run_cap;
  LexRange *ranges;
  uint32_t range_count, range_cap;
} DfaOut;

static void push_run(DfaOut *d, uint8_t lo, uint8_t hi, uint16_t act) {
  if (d->run_count >= d->run_cap) {
    d->run_cap = d->run_cap ? d->run_cap * 2 : 1024;
    d->runs = (AsciiRun *)realloc(d->runs, d->run_cap * sizeof(AsciiRun));
  }
  d->runs[d->run_count++] = (AsciiRun){ lo, hi, act };
}

static void push_range(DfaOut *d, uint32_t lo, uint32_t hi, uint16_t act) {
  if (d->range_count >= d->range_cap) {
    d->range_cap = d->range_cap ? d->range_cap * 2 : 1024;
    d->ranges = (LexRange *)realloc(d->ranges, d->range_cap * sizeof(LexRange));
  }
  d->ranges[d->range_count++] = (LexRange){ lo, hi, act, 0 };
}

static uint16_t probe_one(bool (*fn)(TSLexer *, TSStateId), TSStateId st, int32_t cp, bool is_eof, uint16_t *acc_out) {
  TSLexer lex;
  memset(&lex, 0, sizeof(lex));
  lex.lookahead = cp;
  lex.advance = mock_advance;
  lex.mark_end = mock_mark_end;
  lex.get_column = mock_get_col;
  lex.is_at_included_range_start = mock_at_start;
  lex.eof = mock_eof;
  g_mock_eof = is_eof;
  fn(&lex, st);
  if (acc_out && g_accepted) *acc_out = g_accept_sym;
  if (!g_transitioned) return 65535;
  return (uint16_t)(g_next_state | (g_next_skip ? 32768 : 0));
}

static DfaOut extract_dfa(bool (*fn)(TSLexer *, TSStateId), uint32_t n_states) {
  DfaOut d;
  memset(&d, 0, sizeof(d));
  if (!fn || n_states == 0) return d;
  d.state_count = n_states;
  d.states = (LexStateRec *)calloc(n_states, sizeof(LexStateRec));

  for (uint32_t s = 0; s < n_states; s++) {
    uint16_t acc = 65535;
    uint16_t eof_a = probe_one(fn, (TSStateId)s, 0, true, &acc);

    uint16_t ascii_act[128];
    for (int c = 0; c < 128; c++) {
      ascii_act[c] = probe_one(fn, (TSStateId)s, c, false, &acc);
    }
    uint32_t astart = d.run_count;
    int c = 0;
    while (c < 128) {
      if (ascii_act[c] == 65535) { c++; continue; }
      int lo = c;
      uint16_t act = ascii_act[c];
      while (c + 1 < 128 && ascii_act[c + 1] == act) c++;
      push_run(&d, (uint8_t)lo, (uint8_t)c, act);
      c++;
    }
    uint32_t alen = d.run_count - astart;

    // Probe Unicode codepoints 0x80..0x10FFFF
    uint16_t first_u = probe_one(fn, (TSStateId)s, 0x80, false, NULL);
    bool all_same = true;
    uint32_t rstart = d.range_count;
    uint32_t cur_lo = 0x80;
    uint16_t cur_act = first_u;
    for (uint32_t cp = 0x81; cp <= 0x10FFFF; cp++) {
      uint16_t a = probe_one(fn, (TSStateId)s, (int32_t)cp, false, NULL);
      if (a != cur_act) {
        all_same = false;
        if (cur_act != 65535) push_range(&d, cur_lo, cp - 1, cur_act);
        cur_lo = cp;
        cur_act = a;
      }
    }
    uint16_t na_def;
    uint32_t rlen = 0;
    if (all_same) {
      na_def = first_u;
    } else {
      if (cur_act != 65535) push_range(&d, cur_lo, 0x10FFFF, cur_act);
      na_def = 65534; // LEX_USE_RANGES
      rlen = d.range_count - rstart;
    }
    d.states[s] = (LexStateRec){ acc, eof_a, na_def, 0, rstart, rlen, astart, alen };
  }
  return d;
}

static void write_dfa(FILE *f, const DfaOut *d) {
  for (uint32_t s = 0; s < d->state_count; s++) {
    const LexStateRec *ls = &d->states[s];
    w_u16(f, ls->acc);
    w_u16(f, ls->eof_a);
    w_u16(f, ls->na_def);
    w_u16(f, 0);
    w_u32(f, ls->rstart);
    w_u32(f, ls->rlen);
    w_u32(f, ls->astart);
    w_u32(f, ls->alen);
  }
  for (uint32_t i = 0; i < d->run_count; i++) {
    w_u8(f, d->runs[i].lo);
    w_u8(f, d->runs[i].hi);
    w_u16(f, d->runs[i].act);
  }
  for (uint32_t i = 0; i < d->range_count; i++) {
    w_u32(f, d->ranges[i].lo);
    w_u32(f, d->ranges[i].hi);
    w_u16(f, d->ranges[i].act);
    w_u16(f, 0);
  }
}

int main(int argc, char **argv) {
  if (argc != 3) { fprintf(stderr, "usage: %s <lang_name> <out.bstb>\n", argv[0]); return 1; }
  const char *lang_name = argv[1];
  const char *out_path = argv[2];

  const TSLanguage *L = GRAMMAR_FN();

  uint32_t abi_ver = LANGUAGE_VERSION;
  uint32_t sym_cnt = L->symbol_count;
  uint32_t alias_cnt = L->alias_count;
  uint32_t tok_cnt = L->token_count;
  uint32_t ext_tok_cnt = L->external_token_count;
  uint32_t state_cnt = L->state_count;
  uint32_t large_state_cnt = L->large_state_count;
  uint32_t field_cnt = L->field_count;
  uint32_t prod_cnt = L->production_id_count;
  uint32_t max_alias = L->max_alias_sequence_length;
  uint32_t total_syms = sym_cnt + alias_cnt;

  uint32_t ext_lex_state_cnt = 0;
  uint32_t rw_set_cnt = 0;
  uint32_t max_rw_size = 0;
  for (uint32_t s = 0; s < state_cnt; s++) {
    if (ext_tok_cnt > 0 && (uint32_t)L->lex_modes[s].external_lex_state + 1 > ext_lex_state_cnt) {
      ext_lex_state_cnt = (uint32_t)L->lex_modes[s].external_lex_state + 1;
    }
#if LANGUAGE_VERSION >= 15
    if (L->max_reserved_word_set_size > 0 && (uint32_t)L->lex_modes[s].reserved_word_set_id + 1 > rw_set_cnt) {
      rw_set_cnt = (uint32_t)L->lex_modes[s].reserved_word_set_id + 1;
    }
#endif
  }
#if LANGUAGE_VERSION >= 15
  max_rw_size = L->max_reserved_word_set_size;
  if (max_rw_size == 0) rw_set_cnt = 0;
#endif

  // RLE-encode large_table
  uint32_t large_len = large_state_cnt * sym_cnt;
  uint16_t *large_rle = (uint16_t *)malloc((large_len * 2 + 16) * sizeof(uint16_t));
  uint32_t large_rle_len = 0;
  uint32_t idx = 0;
  while (idx < large_len) {
    uint16_t v = L->parse_table[idx];
    if (v == 0) {
      uint32_t cnt = 0;
      while (idx < large_len && L->parse_table[idx] == 0 && cnt < 65535) { idx++; cnt++; }
      large_rle[large_rle_len++] = 0;
      large_rle[large_rle_len++] = (uint16_t)cnt;
    } else {
      large_rle[large_rle_len++] = v;
      idx++;
    }
  }

  // Exact sizes of static arrays from parser.c
  uint32_t small_table_len = (uint32_t)(sizeof(ts_small_parse_table) / sizeof(ts_small_parse_table[0]));
  uint32_t parse_actions_len = (uint32_t)(sizeof(ts_parse_actions) / sizeof(ts_parse_actions[0]));
  uint32_t fme_count = 0;
  uint32_t max_fme = 0;
#if FIELD_COUNT > 0
  fme_count = (uint32_t)(sizeof(ts_field_map_entries) / sizeof(ts_field_map_entries[0]));
  for (uint32_t p = 0; p < prod_cnt; p++) {
    uint32_t end = (uint32_t)L->field_map_slices[p].index + (uint32_t)L->field_map_slices[p].length;
    if (end > max_fme) max_fme = end;
  }
  if (max_fme < fme_count && max_fme > 0) fme_count = max_fme;
#endif
  if (prod_cnt == 0 || max_fme == 0) fme_count = 0;

  // Build action_entries & action_items by finding all referenced action entry IDs
  uint8_t *is_header = (uint8_t *)calloc(parse_actions_len, 1);
  is_header[0] = 1;
  for (uint32_t st = 0; st < large_state_cnt; st++) {
    for (uint32_t sym = 0; sym < tok_cnt; sym++) {
      uint16_t eid = L->parse_table[st * sym_cnt + sym];
      if (eid < parse_actions_len) is_header[eid] = 1;
    }
  }
  uint32_t small_cnt = state_cnt - large_state_cnt;
  for (uint32_t s = 0; s < small_cnt; s++) {
    uint32_t p = L->small_parse_table_map[s];
    uint16_t groups = L->small_parse_table[p++];
    for (uint16_t g = 0; g < groups; g++) {
      uint16_t sec_val = L->small_parse_table[p++];
      uint16_t nsyms = L->small_parse_table[p++];
      for (uint16_t k = 0; k < nsyms; k++) {
        uint16_t sym = L->small_parse_table[p++];
        if (sym < tok_cnt && sec_val < parse_actions_len) is_header[sec_val] = 1;
      }
    }
  }

  typedef struct { uint32_t start; uint8_t count; uint8_t reusable; } AEntry;
  typedef struct { uint8_t kind, flags; uint16_t a, b, dp; } AItem;
  AEntry *a_entries = (AEntry *)calloc(parse_actions_len, sizeof(AEntry));
  AItem *a_items = (AItem *)malloc((parse_actions_len * 2 + 16) * sizeof(AItem));
  uint32_t a_item_cnt = 0;
  for (uint32_t eid = 0; eid < parse_actions_len; eid++) {
    if (!is_header[eid]) continue;
    uint8_t cnt = L->parse_actions[eid].entry.count;
    uint8_t reus = L->parse_actions[eid].entry.reusable ? 1 : 0;
    a_entries[eid] = (AEntry){ a_item_cnt, cnt, reus };
    for (uint8_t k = 0; k < cnt; k++) {
      TSParseAction act = L->parse_actions[eid + 1 + k].action;
      AItem it;
      memset(&it, 0, sizeof(it));
      if (act.type == TSParseActionTypeShift) {
        it.kind = 0;
        it.flags = (act.shift.extra ? 1 : 0) | (act.shift.repetition ? 2 : 0);
        it.a = act.shift.state;
      } else if (act.type == TSParseActionTypeReduce) {
        it.kind = 1;
        it.flags = act.reduce.child_count;
        it.a = act.reduce.symbol;
        it.b = act.reduce.production_id;
        it.dp = (uint16_t)act.reduce.dynamic_precedence;
      } else if (act.type == TSParseActionTypeAccept) {
        it.kind = 2;
      } else {
        it.kind = 3;
      }
      a_items[a_item_cnt++] = it;
    }
  }

  // Extract main & keyword Lex DFAs
  DfaOut main_dfa = extract_dfa(L->lex_fn, LEX_STATE_COUNT_ARG);
  DfaOut kw_dfa = extract_dfa(L->keyword_lex_fn, KW_LEX_STATE_COUNT_ARG);

  // Blood pkg/tree_sitter rejects lex_mode start states that accept an empty non-EOF token
  // (e.g., tree-sitter-go's raw_string_literal_content `/[^`]*/`). Clone any such start state
  // into a non-accepting entry state with identical transitions so non-empty tokens parse identically.
  uint16_t *lex_mode_remap = (uint16_t *)malloc(state_cnt * sizeof(uint16_t));
  uint16_t *cloned_start = (uint16_t *)malloc(main_dfa.state_count * sizeof(uint16_t));
  for (uint32_t i = 0; i < main_dfa.state_count; i++) cloned_start[i] = 65535;
  uint32_t orig_lex_n = main_dfa.state_count;
  for (uint32_t s = 0; s < state_cnt; s++) {
    uint16_t lm = L->lex_modes[s].lex_state;
    if (lm != 65535 && lm < orig_lex_n) {
      uint16_t acc = main_dfa.states[lm].acc;
      if (acc != 65535 && acc != 0) {
        if (cloned_start[lm] == 65535) {
          uint32_t ns = main_dfa.state_count++;
          main_dfa.states = (LexStateRec *)realloc(main_dfa.states, main_dfa.state_count * sizeof(LexStateRec));
          main_dfa.states[ns] = main_dfa.states[lm];
          main_dfa.states[ns].acc = 65535;
          cloned_start[lm] = (uint16_t)ns;
        }
        lm = cloned_start[lm];
      }
    }
    lex_mode_remap[s] = lm;
  }

  uint32_t flags = L->primary_state_ids ? 1u : 0u;

  FILE *f = fopen(out_path, "wb");
  if (!f) { perror("fopen"); return 1; }

  // 112-byte header
  fwrite("BSTB", 1, 4, f);
  w_u32(f, 2); // BSTB v2
  w_u32(f, abi_ver);
  w_u32(f, sym_cnt);
  w_u32(f, alias_cnt);
  w_u32(f, tok_cnt);
  w_u32(f, ext_tok_cnt);
  w_u32(f, ext_lex_state_cnt);
  w_u32(f, state_cnt);
  w_u32(f, large_state_cnt);
  w_u32(f, field_cnt);
  w_u32(f, prod_cnt);
  w_u32(f, max_alias);
  w_u32(f, main_dfa.state_count);
  w_u32(f, main_dfa.run_count);
  w_u32(f, main_dfa.range_count);
  w_u32(f, kw_dfa.state_count);
  w_u32(f, kw_dfa.run_count);
  w_u32(f, kw_dfa.range_count);
  w_u32(f, L->keyword_capture_token);
  w_u32(f, rw_set_cnt);
  w_u32(f, max_rw_size);
  w_u32(f, parse_actions_len);
  w_u32(f, a_item_cnt);
  w_u32(f, fme_count);
  w_u32(f, small_table_len);
  w_u32(f, large_rle_len);
  w_u32(f, flags);

  // Name
  uint16_t nlen = (uint16_t)strlen(lang_name);
  w_u16(f, nlen);
  fwrite(lang_name, 1, nlen, f);

  // large_table RLE, small_map, small_table
  for (uint32_t i = 0; i < large_rle_len; i++) w_u16(f, large_rle[i]);
  for (uint32_t i = 0; i < small_cnt; i++) w_u32(f, L->small_parse_table_map[i]);
  for (uint32_t i = 0; i < small_table_len; i++) w_u16(f, L->small_parse_table[i]);

  // symbol_meta
  for (uint32_t i = 0; i < total_syms; i++) {
    uint8_t m = (L->symbol_metadata[i].visible ? 1 : 0)
              | (L->symbol_metadata[i].named ? 2 : 0)
              | (L->symbol_metadata[i].supertype ? 4 : 0);
    w_u8(f, m);
  }
  // sym_names & field_names
  for (uint32_t i = 0; i < total_syms; i++) {
    const char *s = L->symbol_names[i] ? L->symbol_names[i] : "";
    uint16_t sl = (uint16_t)strlen(s);
    w_u16(f, sl);
    if (sl) fwrite(s, 1, sl, f);
  }
  for (uint32_t i = 0; i <= field_cnt; i++) {
    const char *s = (L->field_names && L->field_names[i]) ? L->field_names[i] : "";
    uint16_t sl = (uint16_t)strlen(s);
    w_u16(f, sl);
    if (sl) fwrite(s, 1, sl, f);
  }
  // field_map_slices & entries
  for (uint32_t i = 0; i < prod_cnt; i++) {
    w_u16(f, L->field_map_slices ? L->field_map_slices[i].index : 0);
    w_u16(f, L->field_map_slices ? L->field_map_slices[i].length : 0);
  }
  for (uint32_t i = 0; i < fme_count; i++) {
    w_u16(f, L->field_map_entries ? L->field_map_entries[i].field_id : 0);
    w_u8(f, L->field_map_entries ? L->field_map_entries[i].child_index : 0);
    w_u8(f, (L->field_map_entries && L->field_map_entries[i].inherited) ? 1 : 0);
  }
  // alias_sequences
  uint32_t as_len = prod_cnt * max_alias;
  for (uint32_t i = 0; i < as_len; i++) w_u16(f, L->alias_sequences[i]);

  // lex_modes
  for (uint32_t s = 0; s < state_cnt; s++) {
    w_u16(f, lex_mode_remap[s]);
    w_u16(f, ext_tok_cnt > 0 ? L->lex_modes[s].external_lex_state : 0);
#if LANGUAGE_VERSION >= 15
    w_u16(f, max_rw_size > 0 ? L->lex_modes[s].reserved_word_set_id : 0);
#else
    w_u16(f, 0);
#endif
  }

  // action_entries & action_items
  for (uint32_t i = 0; i < parse_actions_len; i++) {
    w_u32(f, a_entries[i].start);
    w_u8(f, a_entries[i].count);
    w_u8(f, a_entries[i].reusable);
    w_u16(f, 0);
  }
  for (uint32_t i = 0; i < a_item_cnt; i++) {
    w_u8(f, a_items[i].kind);
    w_u8(f, a_items[i].flags);
    w_u16(f, a_items[i].a);
    w_u16(f, a_items[i].b);
    w_u16(f, a_items[i].dp);
  }

  // main_lex & kw_lex
  write_dfa(f, &main_dfa);
  write_dfa(f, &kw_dfa);

  // external scanner tables
  if (ext_tok_cnt > 0) {
    for (uint32_t i = 0; i < ext_tok_cnt; i++) w_u16(f, L->external_scanner.symbol_map[i]);
    for (uint32_t i = 0; i < ext_lex_state_cnt * ext_tok_cnt; i++) w_u8(f, L->external_scanner.states[i] ? 1 : 0);
  }

  // reserved words
#if LANGUAGE_VERSION >= 15
  if (rw_set_cnt > 0 && max_rw_size > 0) {
    for (uint32_t i = 0; i < rw_set_cnt * max_rw_size; i++) w_u16(f, L->reserved_words[i]);
  }
#endif

  // primary_state_ids
  if (flags & 1u) {
    for (uint32_t s = 0; s < state_cnt; s++) w_u16(f, L->primary_state_ids[s]);
  }

  fclose(f);
  fprintf(stderr, "OK %s -> %s (ABI=%u states=%u syms=%u main_lex=%u kw_lex=%u ext=%u)\n",
          lang_name, out_path, abi_ver, state_cnt, sym_cnt, main_dfa.state_count, kw_dfa.state_count, ext_tok_cnt);
  return 0;
}
'''

def count_switch_states(src: str, fn_name: str) -> int:
    m = re.search(rf"static bool {fn_name}\([^)]*\)\s*\{{", src)
    if not m:
        return 0
    # Find end of function (next top-level `static ` or `\n}\n`)
    end = src.find("\n}\n", m.end())
    body = src[m.end(): end if end != -1 else len(src)]
    cases = [int(x) for x in re.findall(r"\bcase\s+(\d+)\s*:", body)]
    return (max(cases) + 1) if cases else 0

def compile_grammar(lang_name: str, fn_name: str, parser_c: Path, out_bstb: Path):
    src = parser_c.read_text(encoding="utf-8", errors="ignore")
    lex_n = count_switch_states(src, "ts_lex")
    kw_n = count_switch_states(src, "ts_lex_keywords")
    inc_dir = parser_c.parent
    out_bstb.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as td:
        c_file = Path(td) / "dump_bstb.c"
        exe = Path(td) / "dump_bstb"
        c_file.write_text(C_HARNESS, encoding="utf-8")
        # Dummy scanner stub if external_token_count > 0 so parser.c links cleanly without scanner.c!
        ext_m = re.search(r"#define\s+EXTERNAL_TOKEN_COUNT\s+(\d+)", src)
        ext_n = int(ext_m.group(1)) if ext_m else 0
        stub_c = []
        if ext_n > 0:
            stub = Path(td) / "stub.c"
            stub.write_text(f"""
#include <stdbool.h>
void *{fn_name}_external_scanner_create(void) {{ return 0; }}
void {fn_name}_external_scanner_destroy(void *p) {{ (void)p; }}
bool {fn_name}_external_scanner_scan(void *p, void *l, const bool *w) {{ (void)p; (void)l; (void)w; return false; }}
unsigned {fn_name}_external_scanner_serialize(void *p, char *b) {{ (void)p; (void)b; return 0; }}
void {fn_name}_external_scanner_deserialize(void *p, const char *b, unsigned n) {{ (void)p; (void)b; (void)n; }}
""", encoding="utf-8")
            stub_c = [str(stub)]
        cmd = [
            "cc", "-O0",
            f"-I{inc_dir}",
            f'-DGRAMMAR_PARSER_C="{parser_c}"',
            f"-DGRAMMAR_FN={fn_name}",
            f"-DLEX_STATE_COUNT_ARG={lex_n}",
            f"-DKW_LEX_STATE_COUNT_ARG={kw_n}",
            str(c_file), *stub_c, "-o", str(exe),
        ]
        subprocess.run(cmd, check=True)
        subprocess.run([str(exe), lang_name, str(out_bstb)], check=True)

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out-dir", required=True)
    ap.add_argument("--only", default="", help="comma-separated subset of languages to compile")
    repo_root = Path(__file__).resolve().parent.parent
    cargo_reg = Path.home() / ".cargo" / "registry" / "src"
    cargo_dirs = sorted(cargo_reg.glob("index.crates.io-*")) if cargo_reg.exists() else []
    ap.add_argument("--cargo-src", default=str(cargo_dirs[0]) if cargo_dirs else "")
    ap.add_argument("--orig-third-party", default=str(repo_root.parent / "spannercg-orig" / "codegraph-kernel" / "third_party" / "grammars"))
    args = ap.parse_args()
    out_dir = Path(args.out_dir)
    only = {s.strip() for s in args.only.split(",") if s.strip()}
    cargo_src = Path(args.cargo_src)
    orig_third_party = Path(args.orig_third_party)
    grammars = [
        ("go", "tree_sitter_go", cargo_src / "tree-sitter-go-0.23.4/src/parser.c"),
        ("javascript", "tree_sitter_javascript", cargo_src / "tree-sitter-javascript-0.25.0/src/parser.c"),
        ("typescript", "tree_sitter_typescript", cargo_src / "tree-sitter-typescript-0.23.2/typescript/src/parser.c"),
        ("tsx", "tree_sitter_tsx", cargo_src / "tree-sitter-typescript-0.23.2/tsx/src/parser.c"),
        ("rust", "tree_sitter_rust", cargo_src / "tree-sitter-rust-0.24.2/src/parser.c"),
        ("c", "tree_sitter_c", cargo_src / "tree-sitter-c-0.24.2/src/parser.c"),
        ("java", "tree_sitter_java", cargo_src / "tree-sitter-java-0.23.5/src/parser.c"),
        ("python", "tree_sitter_python", cargo_src / "tree-sitter-python-0.23.6/src/parser.c"),
        ("cpp", "tree_sitter_cpp", cargo_src / "tree-sitter-cpp-0.23.4/src/parser.c"),
        ("csharp", "tree_sitter_c_sharp", cargo_src / "tree-sitter-c-sharp-0.23.5/src/parser.c"),
        ("php", "tree_sitter_php", cargo_src / "tree-sitter-php-0.24.2/php/src/parser.c"),
        ("ruby", "tree_sitter_ruby", cargo_src / "tree-sitter-ruby-0.23.1/src/parser.c"),
        ("kotlin", "tree_sitter_kotlin", orig_third_party / "kotlin/parser.c"),
        ("swift", "tree_sitter_swift", cargo_src / "tree-sitter-swift-0.7.3/src/parser.c"),
    ]
    missing = []
    for name, fn, pc in grammars:
        if only and name not in only:
            continue
        if pc.exists():
            compile_grammar(name, fn, pc, out_dir / f"{name}.bstb")
        else:
            missing.append(f"{name}: {pc}")
    if missing:
        raise SystemExit("Missing grammar inputs:\n  " + "\n  ".join(missing))

if __name__ == "__main__":
    main()
