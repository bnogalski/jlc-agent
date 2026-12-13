# DIAGNOZA E2E clean20 (2026-12-13, Nogal) — bez implementacji napraw

Repo: `rfq-mcp-source` @ `d17b2c7` (branch rfq-mcp, ahead 2). Artefakty: Nogal
`D:\Hermes\Tasks\jlc-ops-e2e-af2774c\clean20\` (skopiowane read-only do
`~/.hermes/profiles/developer/cache/scratch/clean20/`). Live-checki: read-only przez
pinned kontener jlcone (ten sam `Session`/API co profil MCP), zero edycji formularza.

---

## 1. Czemu formularz RFQ odrzuca C36672940

**Werdykt: kod nie istnieje w katalogu SMT JLCPCB — istnieje tylko w namespace Global
Sourcing. Formularz przeszukuje katalog SMT; brak trafienia ⇒ lookup nigdy nie odpowiada
⇒ timeout 45 s. To nie jest błąd selektora w rfq.py.**

Mechanizm, krok po kroku:

1. Model dostał kod z `jlc_global_search` (call **#38**, keyword `SN74LV4T08BQAR`, limit 4):
   oferta `provider=ti_ovs, provider_part=SN74LV4T08BQAR, code=C36672940, mpn=SN74LV4T08BQAR`
   oraz `provider=mouser, provider_part=595-SN74LV4T08BQAR, code=C36672940`.
   MPN oferty == MPN z BOM dokładnie — dobór części był poprawny na poziomie MPN;
   problemem jest **namespace kodu** (`offer.componentCode` z API Global Sourcing), nie selekcja.
2. Plan #64 zawierał `{code: C36672940, quantity: 20}` jako krok 25 (action `add`).
3. `apply_draft` wpisuje **kod** w pole MPN i bluruje: `rfq.py:642`
   `draft.edit("mpn", state, i, code)` — value = `"C36672940"` (dowód: readback #66
   row 25 `mpn: "C36672940"` — raw wpisany string).
4. Strona odpala własny lookup części. Formularz rozwiązuje wiersze **tylko** z katalogu
   SMT JLCPCB (ten sam indeks, który odpytuje `jlc_parts` = `POST
   /overseas-pcb-order/v1/shoppingCart/smtGood/selectSmtComponentList`):
   - live: `jlc_parts("C36672940")` → **total: 0** — kod nie istnieje w katalogu;
   - live: `jlc_parts("SN74LV4T08BQAR")` → **total: 0** — tego MPN w katalogu też nie ma;
   - live: `jlc_parts("C16360")` → total: 2 (kod z wiersza 1, który się rozwiązał) — wzorzec:
     trafienie w katalog ⇒ wiersz się rozwiązuje, brak trafienia ⇒ nigdy.
   - strona publiczna `partdetail/C36672940` nie renderuje strony części (timeout);
     `partdetail/C30740330` i `partdetail/C9900167681` renderują się normalnie.
5. Brak kandydata ⇒ komórka kodu (cells[3]) zostaje pusta, input MPN zostaje surowym
   tekstem (w rozwiązanych wierszach strona **przepisuje** input na model części, np.
   row 1: wpisano `C16360` → readback `mpn: "SN74LVC1G02DBVR"`; row 25: `mpn:"C36672940"` —
   bez przepisania ⇒ lookup nic nie zwrócił). Nie padł też błąd „showed <inny kod>”
   (`rfq.py:455-456`) — komórka kodu nigdy się nie zmieniła.
6. `_verify(phase="lookup")` czeka na `row["code"] == code` + quantity input
   (`rfq.py:449-457`); `Draft.wait` podnosi po `LOOKUP_TIMEOUT = 45.0` (`rfq.py:34`,
   `214-220`, wait w `rfq.py:644-646`) → dokładnie błąd z E2E:
   `RFQ timed out waiting for exact code C36672940 and its quantity input in row 25.`
   (call #65: `stopped_at = {step: C36672940, row: 25, action: add, phase: "part lookup"}`,
   verified=24, submitted=false).

Uwaga: 696535f (LOOKUP_TIMEOUT 45 s) nie jest tu przyczyną — lookup dla nieistniejącego
kodu **nigdy** nie odpowie; dłuższy deadline tylko wydłuża czekanie.

Kod już zna ten mechanizm, ale tylko w innym miejscu: `rfq_global.py:545-548` —
„JLCPCB's BOM Tool only promotes Global Sourcing matches whose **componentCode exists
in JLCPCB's SMT catalog**”. Wiedza nie jest eksponowana do modelu (opis `jlc_global_search`
w `mcp_server.py:366-371` nie ostrzega o namespace; instrukcja serwera linie 59-77 traktuje
`jlc_global_search` i `jlc_parts` jako równorzędne).

**Konsekwencja dla U5 (SN74LV4T08BQAR):** część nie istnieje w katalogu SMT ani pod MPN,
ani pod kodem global sourcing ⇒ w tym formularzu RFQ **nie da się** jej wypełnić żadnym
koderm. Model niczym lepszym nie dysponował.

### Rekomendacja (naprawa, NIE zaimplementowane)

- `mcp_server.py`: w opisie `jlc_global_search` i w instrukcjach serwera dodać ostrzeżenie:
  `offer.code` to componentCode Global Sourcing — **nie gwarantuje** istnienia w katalogu
  SMT; formularz RFQ rozwiązuje wyłącznie kody katalogowe. Przed wpisaniem kodu z global
  search do planu RFQ: zweryfikować `jlc_parts(code)` / `jlc_parts(mpn)`; brak trafienia =
  część niewypełnialna w RFQ (albo placeholder C99xxx consign/global-sourcing, jeśli istnieje).
- Opcjonalnie w `rfq_global.search_global`: anotować oferty flagą obecności w katalogu
  (dodatkowe wywołanie per oferta — albo zostawić weryfikację po stronie modelu przez
  `jlc_parts`, taniej i czytelniej).
- Skill (jlcone-rfq-ui / jlc-ops): reguła „kody do RFQ resolve'uj przez jlc_parts;
  global search służy do odkrywania providerów/stocku, nie do wybierania kodów wierszy”.

---

## 2. Czemu nierozwiązany wiersz blokuje delta-recovery (preview/apply)

**Werdykt: `_plan` skanuje WSZYSTKIE wiersze formularza zanim zaplanuje cokolwiek;
niepusty wiersz bez rozwiązanego C-kodu abortuje cały plan — także plan, którego jedyną
zmianą jest usunięcie tego wiersza. Do tego `remove_rows` nie potrafi w ogóle wyrazić
wiersza nierozwiązanego (podwójna blokada). Formularz jest „zcegły” do ręcznej interwencji.**

Dowody z trace (calls.json):

- **#67**: delta 21 parts + `owned_rows` 1-25 → `RFQ row 25 is unresolved or has an unsupported code: ''.`
- **#68**: delta 21 parts + `owned_rows` 1-24 → ten sam błąd.
- **#69**: `remove_rows: [{row: 25, code: C36672940}]` (jedyna sensowna próba czyszczenia)
  → **ten sam błąd** — skan odrzuca zanim usunięcie zostanie zaplanowane.
- Read działa cały czas (#66, #73) — formularz czytelny, tylko unplannable.

Mechanizm w kodzie (`rfq.py`):

1. **Skan wierszy przed wszystkim**: `_plan` (rfq.py:347-363) iteruje po wszystkich
   wierszach OTWARTEGO formularza. Wiersz 25 po stopie: `mpn="C36672940"` (niepusty ⇒ nie
   `_blank`, bo `_blank` wymaga pustych wszystkich pól — rfq.py:233-234), `code=""` ⇒
   `_code("")` false ⇒ raise w **rfq.py:356-357**:
   `RFQ row 25 is unresolved or has an unsupported code: ''.`
   Skan biegnie przed kontrolą ownership, przed remove_rows, przed cokolwiek.
   Również niepusty wiersz z MPN, który nie jest kodem (np. „user typed”) daje ten sam błąd
   (istniejący test `test_rfq.py::test_collisions_duplicates_unresolved_and_exact_ownership`).
2. `preview()` (rfq.py:424-428) woła `_plan` wprost → wyjątek = odrzucenie całego planu.
3. `apply_draft()` (rfq.py:600-607): ten sam `_plan`, wyjątek opakowany w
   `RFQ preview no longer applies: … No draft edits made.` (fail-closed, zero edycji).
4. **Blokada wyrażalności usunięcia** (nawet gdyby skan przeszedł):
   - `_inputs` (rfq.py:328-343, format w 331-333): każdy entry `remove_rows` musi mieć
     `{row, code}` z dokładnym WIELKIM C-kodem — wiersz nierozwiązany ma `code=""`,
     więc nie da się zbudować payloadu „usuń wiersz z pustym kodem”;
   - `_plan` (rfq.py:368-371): containment `codes.get(code) != i` wymaga, żeby kod
     siedział w komórce kodu tego wiersza — wiersz nierozwiązany nigdy nie trafia do
     `codes` (wypełniane tylko dla rozwiązań, rfq.py:363).
5. Apply jest sekwencyjny i stopuje na pierwszym niepowodzeniu (brak skip-logiki) —
   stop na kroku 25 zostawia formularz w stanie pół-pełnym; feature d17b2c7 (delta-only
   parts + owned_rows) nie pomaga, bo skan jest globalny.

Odtworzenie unit (RED-baseline dla naprawy): **`tests/test_rfq_recovery_deadlock.py`**
(nowy plik, 3 testy, wszystkie zielone na obecnym kodzie = deadlock potwierdzony offline;
pełny suite 160/160 OK, zero zmian w src):

- `test_apply_stop_then_every_recovery_path_is_rejected` — pełny replay E2E: apply stop
  z dokładnym błędem timeoutu, readback row {code:'', mpn:'C36672940', quantity:null},
  delta-preview odrzucone, remove-preview odrzucone, apply-delta odmówione, zero edycji.
- `test_no_payload_can_target_an_unresolved_row` — obie blokady wyrażalności
  (code='' odrzucone w `_inputs`; containment wymaga kodu w komórce; blank też nieosiągalny).
- `test_stopped_form_stays_readable_while_unplannable` — read działa i fingerprint stabilny.

### Rekomendacja (naprawa, NIE zaimplementowane)

- `_plan`: dopuścić wiersze nierozwiązane **objęte remove_rows** — kolejność: najpierw
  zbudować zbiór wierszy do usunięcia, potem skan pozostałych; wiersz „unresolved” przejść
  skan, gdy `{row, kod_z_mpn_lub_dowolny}` jest w remove_rows. Minimalny wariant: skan
  pomija wiersze wskazane do usunięcia (numer wiersza wystarcza; kod niech będzie opcjonalny
  albo porównywany z `mpn` wiersza).
- Rozważyć akcję `clear_row` (czyszczenie pola MPN wiersza nierozwiązanego do stanu blank)
  jako tańszą od usunięcia — blank trafia do `blanks` i jest reużywalny przez `fill_empty`.
- Raport stopu apply (`apply_draft`, rfq.py:676-688): dodać hint recovery — dokładny
  payload (po naprawie), którym można odzyskać sesję, albo jednoznaczne „manual cleanup
  required” zamiast milczenia.
- Przy naprawie: odwrócić asercje w `test_rfq_recovery_deadlock.py` na oczekiwane
  zachowanie (plik jest czerwono-zielonym kontraktem).

---

## 3. U42: C9900167681 (model) vs C30740330 (mapping) — legalna alternatywa czy błąd selekcji?

**Werdykt: nie „podobny MPN”, nie halucynacja — rozjazd SOURCING-ROUTE wymuszony przez
narzędzia. MPN w obu przypadkach to dokładnie TPS62442RQRR. Model wybrał kod mirror-entry
Global Sourcing (consign/placeholder), bo global search zwraca WYŁĄCZNIE taki kod;
kod katalogowy C30740330 nie pojawił się ani razu w 51 wynikach wyszukiwań („C30740330”
nie występuje nigdzie w calls.json), a `jlc_parts` model nie wywołał ani razu (0 użyc;
51× jlc_global_search). To błąd selekcji wywołany brakiem ścieżki do kodu katalogowego,
nie pomyłką dopasowania.**

Live-fakty (read-only, katalog SMT + strony publiczne):

| kod | katalog SMT | maker | stock | min_order | cena | strona publiczna |
|---|---|---|---|---|---|---|
| C30740330 | total 1 (TPS62442RQRR) | Texas Instruments | **20** | 1 | $4.2981 | prawdziwa strona części TI |
| C9900167681 | total 1 (TPS62442RQRR) | **JLCPCB Assembly** | **0** | 441 | $0.0397 | „currently unavailable for purchase… can still be used in assembly”; Consign / Request a Quote |
| C9900167682 | total 1 (TPS6521907RHBR) | JLCPCB Assembly | 0 | 441 | $0.0397 | analogiczny placeholder (U41) |

- `expected.json` details[38]: U42 TPS62442RQRR → C30740330 (z mapping.csv).
- model-vs-expected.csv: U42 expected C30740330, model C9900167681, źródło call #54.
- C9900167681 **istnieje** w katalogu (formularz by go rozwiązał — wniosek z total:1;
  live-form nie sprawdzony, bo apply stopował na wierszu 25, zanim te wiersze próbował —
  RAPORT: „C9900167681 i C9900167682 nie zostały dołączone”). Czyli: formalnie akceptowalny
  przez formularz, semantycznie **inna droga zaopatrzenia** (consign/global-sourcing
  placeholder bez stocku JLC i bez realnego ceniotworu TI) niż zamierza mapping
  (część TI na magazynie JLC, stock dokładnie 20 = sztuk na 20 PCB bez attrition).
- Wzorzec zdrowy (U50 PCA9306DQER): mapping i model zgodnie C440032 — kod katalogowy.

### Rekomendacja (naprawa, NIE zaimplementowane)

- Reguła wyboru kodu do RFQ: **najpierw `jlc_parts(mpn)`**; jeśli katalog ma część
  producenta (maker ≠ „JLCPCB Assembly”) — brać kod katalogowy. Mirror C99xxx tylko gdy
  części katalogowej nie ma (wtedy i tak consign/RFQ-quote).
- E2E/checker: jeśli werdykator wymaga kodów z mapping.csv, prompt sesji musi dawać
  modelowi dostęp do mapping (albo regułę jlc_parts-first) — inaczej rozjazd jest
  strukturalnie nieunikniony.
- `search_global`: rozważyć oznaczenie ofert, których componentCode ma mirror-entry
  „JLCPCB Assembly” vs prawdziwą część katalogową (dla modelu natychmiast widoczne).

---

## Środowisko i granice

- Live-checki wykonane read-only przez pinned kontener jlcone (identyczne API/Session co
  profil MCP; wrapper rfq-mcp-stdio), zero edycji DOM/CDP na RFQ-tab Nogala, zero
  submit/cart/płatności/upload. Formularz na Nogalu pozostał nietknięty.
- Zmiany w repo: **tylko** nowy plik `tests/test_rfq_recovery_deadlock.py` (untracked);
  src bez zmian; suite 160/160 OK (`PYTHONPATH=src python -m unittest discover -s tests`).
- Scratch z artefaktami: `~/.hermes/profiles/developer/cache/scratch/clean20/`
  (calls.json, expected.json, trace.jsonl, messages.json, RAPORT.md, model-vs-expected.csv).
