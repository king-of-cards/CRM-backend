# CRM leads API: add, import, export, edit, archive, and who sees what

Endpoints for leads that the team adds or imports in the CRM, for all four lead sources, the
per-vendor access rules, and the CRM details endpoint `PUT /leads/{source}/{lead_key}/crm`.

- Base path: `/api/v1`
- Auth: every endpoint needs an access token (`Authorization: Bearer <token>`). Missing or
  invalid token: `401`. Admin-only endpoints answer `403 {"detail": "Admin access required"}` to
  vendor logins. A vendor login that isn't linked to a vendor gets
  `403 {"detail": "This login isn't linked to a vendor."}` on every lead endpoint.
- `{source}` is one of `spin`, `whatsapp`, `wedding`, `wedding_planner`. Any other value: `422`.

## Contents

1. [Concepts](#1-concepts)
2. [Fields per source](#2-fields-per-source)
3. [Endpoints](#3-endpoints)
   - [GET fields](#get-crm-leadssourcefields) · [GET template](#get-crm-leadssourcetemplate) ·
     [POST import/preview](#post-crm-leadssourceimportpreview) · [POST import](#post-crm-leadssourceimport) ·
     [GET export](#get-crm-leadssourceexport) · [POST add](#post-crm-leadssource) ·
     [GET lead](#get-crm-leadssourcelead_key) · [PATCH lead](#patch-crm-leadssourcelead_key) ·
     [POST archive / unarchive](#post-crm-leadssourcelead_keyarchive-and-unarchive)
4. [Duplicates](#4-duplicates)
5. [Access: who sees and edits what](#5-access-who-sees-and-edits-what)
6. [Changes to the existing endpoints](#6-changes-to-the-existing-endpoints)
7. [Limits](#7-limits)
8. [File downloads: filenames and CORS](#8-file-downloads-filenames-and-cors)
9. [Dashboard: date filter](#9-dashboard-date-filter)
10. [Lead list filters](#10-lead-list-filters)
11. [Vendor → KOC](#11-vendor--koc)
12. [Users and vendor logins](#12-users-and-vendor-logins)
13. [Dhruva leads](#13-dhruva-leads)
14. [Notifications and hot leads](#14-notifications-and-hot-leads)
15. [Activity and follow-up reminders](#15-activity-and-follow-up-reminders)
16. [View-only role](#16-view-only-role)
17. [Spin: cut-off, gift leads and history upload](#17-spin-cut-off-gift-leads-and-history-upload)
18. [KOC → Dhruva](#18-koc--dhruva)
19. [Several vendors per lead](#19-several-vendors-per-lead)
20. [WhatsApp alerts (KwikEngage)](#20-whatsapp-alerts-kwikengage)
21. [Already with KOC (upload check)](#21-already-with-koc-upload-check)
22. [Spin assignment rules](#22-spin-assignment-rules)
23. [Search in lead lists](#23-search-in-lead-lists)
24. [Default order of the lists (newest first)](#24-default-order-of-the-lists-newest-first)
25. [WhatsApp alerts to vendors](#25-whatsapp-alerts-to-vendors)
26. [Vendor logins: only their own Other wedding services](#26-vendor-logins-only-their-own-other-wedding-services)
27. [Update "Did not pick call"](#27-update-did-not-pick-call)
28. [Filtered lists: caching and the background warm-up](#28-filtered-lists-caching-and-the-background-warm-up)
29. [WhatsApp templates and contacts (managed in the app)](#29-whatsapp-templates-and-contacts-managed-in-the-app)

---

## 1. Concepts

**Origin.** Every lead has an `origin`:

| origin | Meaning |
|---|---|
| `sheet` | Copied from the Google Sheet by the sync (whatsapp, wedding, wedding_planner). Read-only here. |
| `workflow` | A spin lead from the workflow database. Read-only here. Appears only in the spin list and export. |
| `added` | Created with `POST /crm-leads/{source}`. |
| `imported` | Created with `POST /crm-leads/{source}/import`. |

Only `added` and `imported` leads can be read, edited or archived through `/crm-leads`. The sheet
sync never changes them.

**Lead key.** Each lead has a `lead_key`. It identifies the lead everywhere, including the CRM
details endpoint (`PUT /leads/{source}/{lead_key}/crm`).

| Source | Added/imported key | Example |
|---|---|---|
| `spin` | `crm-<number>` | `crm-12` |
| `whatsapp`, `wedding`, `wedding_planner` | `crm-<32 hex characters>` | `crm-3f9a0c…` |

Workflow spin leads keep their numeric id (`101`) and sheet leads keep their sheet key, so a
`crm-` key never clashes with them.

**CRM fields are separate.** Assigned vendor, Update, quoted date/amount, conversion amount, follow-up date and notes
are **not** lead fields. They are stored in `crm_lead_meta` and edited only through
`PUT /leads/{source}/{lead_key}/crm` (see [Access](#5-access-who-sees-and-edits-what) for who may
change which field).

**Assignment.** A lead's vendor is, in this order: the vendor an admin picked (manual); the
sheet's "leads shared" column; the vendor of the lead's branch (spin); the vendors' area rules
(pincode, city, country). It is worked out each time a list loads and shown as the "Assigned to"
chip: `Phodeo` (manual, sheet or branch), `Phodeo · auto` (area rules) or `Unassigned`. A lead
uploaded with an empty "Assigned to", or set to Unassigned by an admin (`assigned_to: "unassigned"`
in `PUT …/crm`), gets no automatic assignment (`crm_lead_meta.auto_assign = 0`): no sheet, branch,
area or gift rule assigns it, until an admin picks a vendor or sets it back to automatic.

**Phone numbers.** A phone is required in every source. Each number is converted to one
E.164 form (`+919845012345`) for duplicate checks across all sources:

- `spin`, `wedding`, `wedding_planner`: India by default. `9845012345`, `09845012345` and
  `+91 98450 12345` are the same number. Other countries need their country code
  (`+44…` or `0044…`).
- `whatsapp` (international): the number must carry its country code (`+971…`, `00971…` or
  `971…`), or the `country` field must say which country it is from (a name such as
  `United Arab Emirates` or `UAE`, an ISO code such as `AE`, or a dial code such as `+971`).
- Numbers that aren't valid for their country are rejected.

**Archived.** Archiving hides a lead from lists, counts, statistics and exports (and from
vendor users entirely, so they get `404` for it). Its phone still counts in duplicate checks, and
its CRM details are kept. It can be unarchived.

**Dates and times.**

- **Uploads** (preview and import) accept only the formats the screens and exports use, or
  `DD-MM-YYYY`; the time is optional:
  - dates: `13 Dec 2026`, `13 December 2026`, `13-12-2026`;
  - date-times: `14 Nov 2026, 10:30 am`, `14 Nov 2026 10:30`, `14-11-2026 10:30`;
  - real Excel date/date-time cells.

  Anything else (`20/12/2026`, `2026-12-20`) is a row error:
  `Use a date like 13 Dec 2026 or 13-12-2026`. This applies to Submitted, Created, spin's
  Event date and other date columns.
- **Event dates** (International and wedding Event date, planner Wedding date) behave like the
  sheet sync instead: any text is accepted and kept as written. A full date is also stored as
  the date (`13 Dec 2026`, `13-12-2026`, `20/12/2026`), while partial dates such as `April 2027`,
  `November 16` or `16th Nov` stay text. For the planner, a full date is the first day and anything
  else becomes the wedding month's text. The only error is text longer than the column (100
  characters; planner wedding month 50).
- **JSON requests** (single add and edit) accept the same, plus ISO (`2026-12-20`,
  `2026-11-14T05:00:00Z`).
- A time without a time zone is read as **India time (IST)**. Times are stored in UTC.

---

## 2. Fields per source

Each source has the columns of its list screen (the same columns as the export and template,
see [export](#get-crm-leadssourceexport)), plus optional extra columns. In uploads a column is
recognised by its **label**, key or an alias; case, spaces and punctuation don't matter. In JSON
requests use the **key**. **Only the phone is required**, in every source.
`GET /crm-leads/{source}/fields` returns the same definitions.

Export columns that are shown but never read back are listed under each source as
**read-only**: in a preview they are reported in `read_only_columns` and ignored.

**Field types**

| type | Accepts | Stored as |
|---|---|---|
| `text` | Any text up to `max_length` | Text |
| `email` | A valid email address | Lower case |
| `phone` | See [Phone numbers](#1-concepts) | As the sync stores it, plus the E.164 form |
| `country` | Country name, ISO code or dial code | Text |
| `date` | See dates above | Date |
| `event_date` | Any text, like the sheet sync (see Event dates above) | The text as written, plus the date when it is one |
| `datetime` | See date-times above. Empty means now. | UTC date-time |
| `month` | `December 2027`, `Dec 2027`, `12/2027`, `2027-12` | `December 2027` |
| `int` | Whole number, commas allowed | Number |
| `money` | `2500000`, `25,00,000`, `₹25,00,000`, `25L`, `1.5 lakh` | Rupees |
| `bool` | `Yes`/`No`, `Y`/`N`, `true`/`false`, `1`/`0` | Boolean |
| `range` | `₹10–20`, `10-20`, `10_20` (₹ and dashes are normalised) | Text such as `10-20` |
| `budget` | `150000`, `₹1,50,000`, `50k`, `1.5 lakh` | The text, plus the amount in rupees when readable |
| `pincode` | 6 digits | Digits |
| `branch` | Spin: a branch **name** as on the Branches page (in JSON also its numeric id) | Branch id |
| `assigned` | `Phodeo` (manual), `Automatic` / `Auto` / `Phodeo · auto` (automatic), `Unassigned` or empty | In `crm_lead_meta` (see below) |
| `location` | Spin: `Bangalore · 560011`; the 6-digit pincode in it is saved | The pincode |
| `wedding_when` | Planner: a date (fills the first day), or a month or any other text (fills the wedding month) | First day or wedding month |

**"Assigned to"** (`assigned_to`) is not stored on the lead:

| Value | Uploads | Single add |
|---|---|---|
| A vendor name, e.g. `Phodeo` | Manual assignment to that vendor | Same |
| `Automatic` or `Auto` (any case), or `Phodeo · auto` | Automatic (as if empty in a single add) | Automatic |
| `Unassigned` | Unassigned: no automatic assignment | Same |
| empty | **Unassigned**: no automatic assignment | **Automatic** |
| Unknown or inactive vendor | Row error `Unknown vendor 'X'` | `422` |

### spin

| Key | Label (column) | Type | Max | Upload aliases |
|---|---|---|---|---|
| `name` | Lead | text | 150 | name, full name |
| `email` | Email | email | 150 | email address |
| `phone` | **Contact** (required) | phone | 20 | phone, mobile, phone number, contact number, whatsapp number |
| `branch` | Branch | branch | | store, branch name |
| `location` | Location | location | | |
| `occasionType` | Occasion | text | 100 | occasion type |
| `occasionDate` | Event date | date | | occasion date |
| `estimatedBudgetPerCard` | Budget | range | 100 | budget per card, estimated budget per card |
| `otherWeddingServices` | Other wedding services | text | 500 | |
| `quantityRequired` | Quantity required | int | | |
| `assigned_to` | Assigned to | assigned | | assigned to, vendor |
| `created_at` | Created | datetime | | created at |

Other wedding services naming `Wedding Gifts & Return Gifts` makes a gift lead (Kraftyz as an extra
vendor by the partner rules, see [section 22](#22-spin-assignment-rules)).
Assigned to accepts several vendors, comma-separated ([section 19](#19-several-vendors-per-lead)).
Read-only: Branch code, Quoted date. Uploads only: Update, Quoted amount, Conversion amount (see below).
Extra columns: Pincode (`pincode`), Lead occasion (`occasion`), Bride/Groom name, Bride/Groom
phone, Event venue, Coverage days, Service, Service types, Service budget, Service quantity. Indian numbers are stored in the workflow's 10-digit
form; `occasionDate` as `YYYY-MM-DD`.

### whatsapp (International)

| Key | Label (column) | Type | Max | Upload aliases |
|---|---|---|---|---|
| `phone` | **Lead** (required) | phone | 32 | phone, contact, whatsapp, whatsapp number, mobile, number |
| `country` | Country | country | 100 | |
| `event_date` | Event date | event_date | 100 | wedding date |
| `assigned_to` | Assigned to | assigned | | |
| `submitted_at` | Submitted | datetime | | submitted at, submission time, timestamp |

Read-only: Quoted date. Uploads only: Update, Quoted amount, Conversion amount (see below).

### wedding (Wedding & event photography)

| Key | Label (column) | Type | Max | Upload aliases |
|---|---|---|---|---|
| `name` | Lead | text | 200 | name, full name |
| `email` | Email | email | 254 | email address |
| `phone` | **Contact** (required) | phone | 50 | phone, contact number, mobile |
| `occasion` | Occasion | text | 100 | what is the occasion |
| `event_date` | Event date | event_date | 100 | |
| `city` | City | text | 200 | city event location, location |
| `budget` | Budget | budget | 100 | photography budget |
| `assigned_to` | Assigned to | assigned | | |
| `submitted_at` | Submitted | datetime | | timestamp, submitted at |

Read-only: Quoted date. Uploads only: Update, Quoted amount, Conversion amount (see below). `is_repeat` is set automatically
when the phone already exists in this source.

### wedding_planner

| Key | Label (column) | Type | Max | Upload aliases |
|---|---|---|---|---|
| `name` | Lead | text | 200 | name, full name |
| `role` | Role | text | 100 | you are the |
| `email` | Email | email | 254 | email address |
| `phone` | **Contact** (required) | phone | 32 | phone, whatsapp number, contact number |
| `wedding_when` | Wedding date | wedding_when | | |
| `city` | Wedding city | text | 200 | wedding city destination, city |
| `total_guests` | Guests | int | | total guests |
| `guests_staying` | Guests staying | int | | |
| `total_budget` | Budget | money | | total budget |
| `budget_range` | Budget range | text | 100 | |
| `assigned_to` | Assigned to | assigned | | |
| `updated` | Updated | datetime | | last updated |

Read-only: Estimate, Fits budget, Quoted date, Last step. Uploads only: Update, Quoted amount, Conversion amount (see below).
Extra columns: Wedding month, First day of celebrations, Wedding type, Family home city, Kind of
place, Traditions, Food, Alcohol, Budget includes jewellery and outfits, Jewellery and outfits,
Priority 1–3, Shortlisted vendors, Consent: share plan, Consent: offers on WhatsApp.

**Uploads only (new leads):** three CRM columns are read from bulk uploads and saved in
`crm_lead_meta` with the new lead (like Assigned to). They aren't add/edit form fields; change
them later with `PUT /leads/…/crm`. Each row's `values` carries them under these keys:

| Key | Label | Accepted | Rules |
|---|---|---|---|
| `update_status` | Update | a code (`will_call_back`) or its label (`Will call back`), any case; empty or `Pending` = Pending. Also `Didnt pickup call`, `Did not pick`, `Not reachable`, `Non reachable`, `Switched off` (any case, punctuation ignored) = `did_not_pick_call` | Unknown value: row error |
| `quoted_amount` | Quoted amount | rupees: `150000`, `1,50,000`, `₹1,50,000`, `1.5 lakh` | 0 to 10,00,00,000, else a row error |
| `conversion_amount` | Conversion amount | same | same |

Duplicates are skipped as before, so an existing lead's CRM details never change through an
upload. A new lead that is automatic, Pending and without amounts gets no `crm_lead_meta` row.

**Never taken from uploads or add/edit:** quoted date, notes (set with `PUT /leads/…/crm`),
"leads shared", and fields only the planner tool or the workflow fill in. Unknown keys in
`values` are ignored.

---

## 3. Endpoints

### Lead object

`get`, `add`, `edit`, `archive` and `unarchive` return a lead in this shape:

```json
{
  "source": "spin",
  "lead_key": "crm-12",
  "origin": "added",
  "archived": false,
  "created_at": "2026-11-14T05:00:00+00:00",
  "updated_at": "2026-11-14T05:00:00+00:00",
  "values": {
    "phone": "9845012345",
    "name": "Asha Rao",
    "branch": 4,
    "pincode": "560011",
    "occasionDate": "2026-12-20"
  }
}
```

`values` holds every field of the source (`null` when empty). In this object, dates are
ISO (`YYYY-MM-DD`), date-times are ISO 8601 in UTC, and `branch` is the branch id.
`phone` comes back as stored:

| Source | `values.phone` |
|---|---|
| `spin` | `9845012345` (Indian numbers) or `+971…` |
| `whatsapp`, `wedding_planner` | `+919845012345` |
| `wedding` | As typed |

### Error format

Validation errors (`422`) from these endpoints use this body:

```json
{
  "detail": {
    "message": "Please fix the highlighted fields.",
    "errors": [
      { "field": "phone", "message": "Phone is required" },
      { "field": "email", "message": "Not a valid email address" }
    ]
  }
}
```

A `422` with FastAPI's standard list-shaped `detail` means the request itself is malformed (for
example an unknown `{source}`, or a body that isn't JSON).

Every other error has `{"detail": "<message>"}`, except `409` duplicates (see
[POST add](#post-crm-leadssource)).

`503 {"detail": "Duplicate check against the workflow leads isn't possible right now. Try again shortly."}`
can come from any endpoint that checks duplicates (preview, import, add, edit) when the
workflow database is configured but can't be reached.

---

### `GET /crm-leads/{source}/fields`

Field definitions for building forms and the import column mapping.

**Response `200`**

```json
{
  "source": "spin",
  "label": "Spin leads",
  "fields": [
    {
      "key": "phone",
      "label": "Contact",
      "type": "phone",
      "required": true,
      "max_length": 20,
      "help": "Indian numbers can be written without +91; other countries need their country code."
    }
  ],
  "branches": [ { "id": 4, "name": "Jayanagar", "city": "Bangalore" } ]
}
```

`branches` is only present for `spin`, sorted by name.

---

### `GET /crm-leads/{source}/template`

Admin only. Downloads an import file with the uploadable columns. Exports add read-only columns
such as `Hot`; those are recognized during preview and are not imported.

| Query | Values | Default |
|---|---|---|
| `format` | `xlsx`, `csv` | `xlsx` |

**Response `200`:** a file with `Content-Disposition: attachment; filename="<source>-leads-template-YYYY-MM-DD.<ext>"`.

- **Excel** has these sheets:
  - **Leads:** the export's header row and one example row in the screen's formats. The phone
    column is red (required) and read-only columns are grey.
  - **Instructions:** how to fill in each column; read-only columns are marked "ignored on upload".
  - **Lists:** the values for the dropdowns on the Leads sheet: branch names (spin) and every
    "Assigned to" choice (`Automatic`, `Unassigned`, then each active vendor; uploads
    still accept `<vendor> · auto` from exported files).
- **CSV** (UTF-8 with BOM): the header row and the example row.

Delete the example row before uploading, or it will be imported as a lead.

---

### `POST /crm-leads/{source}/import/preview`

Checks an uploaded file and returns every row with its errors and duplicate status.
**Nothing is saved.**

**Request:** `multipart/form-data` with these fields:

| Field | Required | Meaning |
|---|---|---|
| `file` | ✔ | The `.xlsx` or `.csv` file. |
| `sheet_name` | | Excel only: the sheet to read, up to 31 characters (Excel's limit). If it's missing or empty, the sheet named `Leads` is read, or else the first sheet. An exact name wins; otherwise a single match ignoring case and surrounding spaces is used. Ignored for CSV. |

- **Excel `.xlsx`** (main format; detected by content or name). Formulas are read as their
  last saved value.
- **CSV** (`.csv`, `.txt`, or no file name). UTF-8 (with or without BOM) or Windows-1252.
  The delimiter (comma, semicolon or tab) is detected from the first line.
- The first non-empty row is the header. Empty rows are skipped. Row numbers in the
  response are the row numbers as shown in Excel.
- Columns are matched to fields by label, key or alias. If two columns match the same
  field, the first one wins. Read-only export columns (Quoted date, Branch code, …) are
  listed in `read_only_columns`; other columns that match no field in `ignored_columns`.
  Update, Quoted amount and Conversion amount are read (see [Uploads only](#2-fields-per-source)).
- Admin only.

**Response `200`**

```json
{
  "source": "spin",
  "columns": { "Phone": "phone", "Name": "name", "Branch": "branch" },
  "ignored_columns": ["Notes from sales"],
  "read_only_columns": ["Branch code", "Quoted date"],
  "rows": [
    {
      "row": 2,
      "status": "ok",
      "values": { "phone": "9845020001", "name": "Asha", "branch": 4, "occasionDate": "20 Dec 2026", "assigned_to": "Unassigned" },
      "errors": [],
      "duplicate": null,
      "warnings": [ { "type": "other_source", "sources": ["wedding"] } ],
      "phone_e164": "+919845020001"
    },
    {
      "row": 3,
      "status": "error",
      "values": { "phone": "9845020002", "email": "not-an-email" },
      "errors": [ { "field": "email", "message": "Not a valid email address" } ],
      "duplicate": null,
      "warnings": []
    },
    {
      "row": 5,
      "status": "duplicate",
      "values": { "phone": "+91 98450 20001" },
      "errors": [],
      "duplicate": { "reason": "in_file", "duplicate_of_row": 2 },
      "warnings": [],
      "phone_e164": "+919845020001"
    }
  ],
  "counts": {
    "total": 8,
    "ok": 2,
    "errors": 3,
    "duplicates": 3,
    "duplicates_by_reason": {
      "in_file": 1,
      "existing_sheet": 0,
      "existing_workflow": 1,
      "existing_added": 1
    },
    "other_source_warnings": 1
  }
}
```

**Row fields**

| Field | Meaning |
|---|---|
| `row` | Row number in the file. |
| `status` | `duplicate` (the same phone and no conflicting filled field as an existing lead or an earlier row of the file; skipped), else `error` (no usable phone, or field errors), else `ok` (will be imported). A duplicate stays a duplicate even if other fields have errors; those errors are still listed, for information. |
| `values` | Every field of the source (abbreviated above). Values are cleaned, in upload formats: dates `20 Dec 2026`, date-times `14 Nov 2026, 10:30 am` (IST), numbers, booleans, branch as id, `assigned_to` as `Phodeo` / `Phodeo · auto` / `Automatic` / `Unassigned`. A field that has an error keeps the text as written. Send these to `POST /import` unchanged, or after the user fixes them. |
| `errors` | `[{field, message}]`, empty when the row is valid. |
| `duplicate` | `null`, or a duplicate object. See [Duplicates](#4-duplicates). |
| `fill` | Spin only, `ok` rows: `{workflow_id, fields: {key: value}}` — the empty fields that will be filled from the workflow ("Spin game") lead with this phone when the row is saved ([Filling from Spin game](#filling-from-spin-game)). Left out when there is nothing to fill. |
| `fill_skipped` | Spin only: why no workflow lead could be used (conflicting fields, equally close, several and no created date). The row is still imported, unfilled. |
| `warnings` | Non-blocking. `{"type": "other_source", "sources": [...]}` lists the other sources where the phone exists. |
| `phone_e164` | The normalised phone. Present only for rows without errors. |

**Counts:** `total = ok + errors + duplicates`. `duplicates_by_reason` always contains all
four reasons. `other_source_warnings` counts rows that have an `other_source` warning (rows
with errors are never checked against other sources).

**Errors**

| Status | `detail` |
|---|---|
| 400 | `The file is larger than 5 MB.` |
| 400 | `The file is empty.` |
| 400 | `Upload an Excel (.xlsx) or CSV file.` |
| 400 | `This is not a readable Excel (.xlsx) file.` |
| 400 | `There is no sheet named "April" in this file. Sheets in the file: "Instructions", "Leads", "March batch".` |
| 400 | `The file has no header row.` |
| 400 | `The file has more than 5,000 rows. Split it into smaller files.` |
| 400 | `The file has no Contact (phone) column. Use the template's column names.` (the label of the source's phone column) |
| 400 | `The file has no leads (only a header row).` |
| 422 | `sheet_name` longer than 31 characters (FastAPI validation format) |
| 503 | Workflow duplicate check unavailable (see [Error format](#error-format)). |

---

### `POST /crm-leads/{source}/import`

Saves rows as leads with `origin = imported`. Every row is validated and checked for
duplicates again on the server, whatever the preview said. Rows that pass are saved
together in one transaction. Rows with errors and **all duplicates are skipped**: there is
no override for imports.

**Request (JSON)**

```json
{
  "rows": [
    { "row": 2, "values": { "phone": "9845020001", "name": "Asha", "branch": 4 } },
    { "row": 3, "values": { "phone": "9845020002", "email": "not-an-email" } }
  ]
}
```

- `row`: an integer ≥ 1, echoed back in the results. Use the preview's row number.
- `values`: field key to value, as in [Fields per source](#2-fields-per-source).
- At most 5,000 rows.
- Rows within the request are checked against each other (`in_file`), in the order sent.

**Response `200`:** the same shape as the preview, with these differences:

- Saved rows have `status: "imported"` and a `lead_key`.
- `counts` has two more numbers: `imported` and `skipped` (`skipped = total - imported`).

```json
{
  "source": "spin",
  "rows": [
    {
      "row": 2,
      "status": "imported",
      "lead_key": "crm-13",
      "values": { "phone": "9845020001", "name": "Asha", "branch": 4 },
      "errors": [],
      "duplicate": null,
      "warnings": [],
      "phone_e164": "+919845020001"
    },
    {
      "row": 3,
      "status": "error",
      "values": { "phone": "9845020002", "email": "not-an-email" },
      "errors": [ { "field": "email", "message": "Not a valid email address" } ],
      "duplicate": null,
      "warnings": []
    }
  ],
  "counts": {
    "total": 2,
    "ok": 1,
    "errors": 1,
    "duplicates": 0,
    "duplicates_by_reason": { "in_file": 0, "existing_sheet": 0, "existing_workflow": 0, "existing_added": 0 },
    "other_source_warnings": 0,
    "imported": 1,
    "skipped": 1
  }
}
```

Each saved row's "Assigned to" is stored in `crm_lead_meta`: a vendor name = manual,
`Automatic`, `Auto` or `<vendor> · auto` = automatic, **empty or `Unassigned` = unassigned** (no automatic assignment).

Importing the same file twice is safe: the second time every row is reported as a duplicate.
The same goes for an exported file: its rows show as already existing (`existing_sheet`,
`existing_workflow` or `existing_added`). Admin only.

**Errors**

| Status | Cause |
|---|---|
| 400 | `No rows to import.` (empty `rows`) |
| 422 | More than 5,000 rows, or a malformed body (FastAPI validation format) |
| 503 | Workflow duplicate check unavailable |

---

### `GET /crm-leads/{source}/export`

Downloads **exactly what the requesting user's list shows** for the source: the same leads
(vendor users: only their own), filters, sort, columns, headers, order and display formats,
across all pages. **Archived leads, and sheet rows removed from the sheet, are never exported.**
Admins and vendor users.

There is one route per source, because each list has its own filters. `format` is
`xlsx` (default) or `csv` for all of them.

| Route | Query parameters |
|---|---|
| `GET /crm-leads/spin/export` | The `GET /spin-leads` filters (see [Lead list filters](#10-lead-list-filters)), `sort`, `order` (default `asc`) |
| `GET /crm-leads/whatsapp/export` | The `GET /whatsapp-leads` filters, `sort` (`submitted_at` default, `event_date`, `country`, `phone`, `first_seen_at`), `order` (default `desc`) |
| `GET /crm-leads/wedding/export` | The `GET /wedding-leads` filters, `sort` (`submitted_at` default, `event_date`, `budget_amount`, `name`, `city`), `order` (default `desc`) |
| `GET /crm-leads/wedding_planner/export` | The `GET /wedding-plans` filters, `sort` (`updated` default, `wedding_date`, `total_budget`, `total_guests`, `plan_estimate`, `name`), `order` (default `desc`) |

Each export uses exactly the same filter code as its list, so it always contains the list's leads
in the list's order. The validation errors are the same too.

**Response `200`:** a file with `Content-Disposition: attachment; filename="<source>-leads-YYYY-MM-DD.<ext>"`.

**Columns** (each list screen flattened: Lead and its subtitle, Contact, the screen's columns in
order, the CRM columns, then the trailing column), with an example row. Vendor logins get the
same columns **without Assigned to**:

**spin**

| Lead | Email | Contact | Branch | Branch code | Location | Occasion | Event date | Budget | Assigned to | Update | Quoted amount | Quoted date | Conversion amount | Created |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| Asha Rao | asha@example.com | +919845012345 | Jayanagar | JNG-004 · Bangalore | Bangalore · 560011 | Wedding | 20 Dec 2026 | ₹10–20 | Phodeo | Interested | ₹45,000 | 20 Nov 2026 | | 14 Nov 2026, 10:30 am |

**whatsapp**

| Lead | Country | Event date | Assigned to | Update | Quoted amount | Quoted date | Conversion amount | Submitted |
|---|---|---|---|---|---|---|---|---|
| +971501234567 | United Arab Emirates | 20 Dec 2026 | OHP · auto | Pending | | | | 14 Nov 2026, 10:30 am |

**wedding**

| Lead | Email | Contact | Occasion | Event date | City | Budget | Assigned to | Update | Quoted amount | Quoted date | Conversion amount | Submitted |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| Ravi Kumar | ravi@example.com | +919845010003 | Wedding | 20 Dec 2026 | Bangalore | ₹1,50,000 | Phodeo · auto | Converted | ₹60,000 | 20 Nov 2026 | ₹55,000 | 14 Nov 2026, 10:30 am |

**wedding_planner**

| Lead | Role | Email | Contact | Wedding date | Wedding city | Guests | Guests staying | Budget | Budget range | Estimate | Fits budget | Assigned to | Update | Quoted amount | Quoted date | Conversion amount | Updated | Last step |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| Meera | Bride | meera@example.com | +919845010004 | 20 Dec 2027 | Udaipur | 300 | 120 | ₹25,00,000 | 20L–30L | ₹23,10,000 | Yes | OHP · auto | Will call back | ₹24,00,000 | 20 Nov 2026 | | 14 Nov 2026, 10:30 am | pdf |

Notes:
- Spin: Branch is the branch name (`Hyderabad - Kondhapur`), Branch code is code and city
  (`HYB-007 · Hyderabad`), and Location is the area (the lead's city, else the area of its
  pincode, else the branch's city) and the pincode (`Hyderabad · 500084`). Branches come from the
  Branches page, else the 12 built-in stores the screen also uses; an unknown branch id leaves
  these cells empty. Occasion, Event date and Budget come from the same fields the screen uses
  (occasion type, occasion date, budget per card). Uploads accept the same branch names.
- Planner: Wedding date is the first day of celebrations, or the wedding month as text
  (`December 2027`) when there's no date.
- Lead is the name only (empty when there is none), so a re-upload never saves a phone or Plan ID
  as a name. Countdown text ("in 36 days") isn't exported.
- Update values: `Pending` (empty), `Converted`, `Not converted`, `Already purchased somewhere else`,
  `Already purchased with us`, `Will call back`, `Did not pick call`, `Interested`, `Not interested` (the
  Vendor → KOC labels).
  They upload back, as do the amounts.

**Formatting**

| | Excel (.xlsx) | CSV |
|---|---|---|
| Dates | Date cells, display format `dd mmm yyyy` → `20 Dec 2026` | `20 Dec 2026` |
| Date-times | Date-time cells in IST, format `d mmm yyyy, hh:mm am/pm` → `14 Nov 2026, 10:30 am` | `14 Nov 2026, 10:30 am` |
| Phone (Lead/Contact) | Text cells, with country code: `+919845012345` | Text, formula-safe: `'+919845012345` |
| Money | Number cells (full rupees) with a ₹ format and Indian grouping → `₹1,50,000` | Plain number: `150000` |
| Spin budget ranges | Text `₹10–20` | `₹10–20` |
| Assigned to | The chip text: `Phodeo`, `Phodeo · auto` or `Unassigned`. **Admins only:** vendor logins' exports leave this column out | Same |
| Fits budget | `Yes` / `No` | `Yes` / `No` |
| Other text | Always a text cell, never a formula | Values starting with `=`, `+`, `-`, `@`, tab or CR get a leading `'` |
| Other | Header row bold and frozen | UTF-8 with BOM, comma-separated, CRLF line endings |

The upload parser accepts all of these back (including `₹` amounts, `₹10–20`, `Phodeo · auto`
and the date/date-time texts), plus `DD-MM-YYYY`.

**Errors**

| Status | `detail` |
|---|---|
| 400 | `This export has 61,234 leads; the limit is 50,000. Narrow the filters and try again.` |
| 400 | `Invalid sort column` (spin) |
| 403 | Vendor login without a vendor |
| 503 | `Read database is not configured` / `Read database unavailable` / `Read database query timed out` (spin: workflow database) |

---

### `POST /crm-leads/{source}`

Adds one lead (`origin = added`). Not for spin: `POST /crm-leads/spin` answers
`405 {"detail": "Spin leads can only be added by bulk upload"}`.

**Request (JSON)**

```json
{
  "values": { "phone": "98450 10001", "name": "Asha", "branch": "Jayanagar", "occasionDate": "20-12-2026" },
  "allow_duplicate": false
}
```

- `values`: field key to value. Strings, numbers and booleans are accepted. For spin,
  `branch` can be the branch name or its numeric id.
- `allow_duplicate` (default `false`): save even if the same lead ([Duplicates](#4-duplicates)) already exists in this
  source. Available only on this endpoint.
- `values.assigned_to` (optional): a vendor name = manual, `Unassigned` = unassigned, empty,
  `Automatic`, `Auto` or `<vendor> · auto` = automatic.
- Admin only, like every `/crm-leads` endpoint except export.

**Response `201`**

```json
{
  "lead": { "source": "spin", "lead_key": "crm-12", "origin": "added", "archived": false, "...": "..." },
  "warnings": [
    { "type": "other_source", "sources": ["wedding"] },
    { "type": "duplicate_allowed", "duplicate": { "reason": "existing_added", "lead_key": "crm-7", "created_at": "…", "archived": false } }
  ]
}
```

`warnings` is empty in the usual case. `duplicate_allowed` appears only when
`allow_duplicate` was used and a duplicate existed.

**Errors**

| Status | Body |
|---|---|
| 409 | Duplicate (below) |
| 422 | Field errors (see [Error format](#error-format)) |
| 503 | Workflow duplicate check unavailable |

**`409` duplicate body**

```json
{
  "detail": {
    "message": "A lead with this phone number already exists.",
    "duplicate": { "reason": "existing_sheet", "lead_key": "5f1c…" },
    "warnings": [ { "type": "other_source", "sources": ["whatsapp"] } ]
  }
}
```

The `duplicate` object follows [Duplicates](#4-duplicates) (same phone, no conflicting field). It is never
`in_file` here. The `message` is "This lead already exists (the same phone and every other field).".

---

### `GET /crm-leads/{source}/{lead_key}`

Returns one added/imported lead (archived ones too), for example to fill the edit form.

**Response `200`:** `{ ...lead object }` (the object itself, not wrapped in `lead`).

**Errors**

| Status | `detail` |
|---|---|
| 404 | `Lead not found` |
| 409 | `This lead comes from the Google Sheet and can't be changed here.` (spin: `…from the workflow (spin wheel)…`) |

---

### `PATCH /crm-leads/{source}/{lead_key}`

Edits an added/imported lead (archived ones too). Only the fields sent are changed.

**Request (JSON)**

```json
{ "values": { "name": "Asha R", "email": null } }
```

- Send `null` (or `""`) to clear a field. `phone` can't be cleared.
- Unknown keys, and `assigned_to`, are ignored (change the assignment with
  `PUT /leads/{source}/{lead_key}/crm`). If no known key is sent:
  `422 {"detail": {"message": "Nothing to change.", "errors": []}}`.
- `whatsapp`: the stored phone already includes its country code, so changing `country` alone
  doesn't change the number. To fix a number read with the wrong country, send `phone`
  (with its country code) together with `country`.
- Every edit re-runs the duplicate check ([Duplicates](#4-duplicates)), ignoring the lead itself. There is no
  `allow_duplicate` here: a duplicate is always refused with `409`.

**Response `200`:** `{ "lead": { ...lead object } }`

**Errors:** `404` / `409` (sheet or workflow lead) as in GET, `409` duplicate (same body as add),
`422` field errors, `503` workflow duplicate check unavailable.

---

### `POST /crm-leads/{source}/{lead_key}/archive` and `/unarchive`

`archive` hides the lead from lists, counts and exports. The phone still counts in duplicate
checks and the CRM details are kept. `unarchive` shows it again. No request body. Calling
either one twice is harmless.

**Response `200`:** `{ "lead": { ...lead object, "archived": true } }`

**Errors:** `404` / `409` as in GET.

---

## 4. Duplicates

**A duplicate is the same phone with no conflicting field**, in every section (Spin, International,
Wedding, Wedding planner, KOC → Dhruva uploads; Vendor → KOC and Dhruva → KOC follow the same rule,
see their sections): the phone (as E.164) matches, and **every field filled in the new row equals the
existing lead's value** after normalising: trimmed, spaces collapsed, any case, dates as
`YYYY-MM-DD` (13-12-2026, 13 Dec 2026, 12/20/2026 …), numbers without `.0`, budget ranges with `-`
(`10_20` = `₹10–20`), Wedding budgets as amounts (`1.5 lakh` = `150000`), N/A-like = empty (`N/A`,
`-`, `nil` …).
- A field **empty in the new row** is ignored, and a field **empty in the existing lead** is no
  conflict either: an upload with only a phone and a name is a duplicate of today's live workflow
  lead with the same phone and name, even though that lead also has an email, pincode and budget.
- A **filled field that differs from a filled existing value** makes it another lead (the same phone
  with another name, event date, email … is not a duplicate).

- **Compared:** the lead's own template fields. **Not compared:** read-only columns (Branch code,
  Quoted date, Hot, Estimate …), the CRM columns (Assigned to, Update, amounts, comments,
  follow-up) and the arrival date (Created / Submitted / Updated / Received: empty means the upload
  time). A workflow branch id the CRM doesn't know counts as empty (exports show it empty).
- **Applies to:** bulk upload (against existing leads, live workflow rows mapped to the template
  fields the way the export does, and earlier rows of the file: a later row with fewer or more fields
  filled is a repeat when nothing conflicts), single add and edit (an edit that makes a lead the same
  as another answers `409`).
- **Uploaded twice already?** `scripts/find_spin_duplicates.py` (read-only) lists uploaded Spin leads
  (`crm_spin_leads`, not archived) that are the same lead as a live workflow row under this rule (id,
  key, name, phone, created date, the matching workflow ids), so they can be archived:
  `venv\Scripts\python scripts\find_spin_duplicates.py`.
- **Unchanged:** archived leads still count; Spin workflow rows before the cut-off are ignored;
  `also_in` and `other_source` stay phone-only.

Each row (or add) gets at most one `duplicate` object. When several apply, the first match in this
order wins: `existing_sheet`/`existing_workflow`, then `existing_added`, then `in_file`. In uploads a
duplicate wins over field errors: order **existing > in_file > errors** (the fields with errors are
compared as empty, and the errors are still listed, for information).

| `reason` | When | Extra fields |
|---|---|---|
| `existing_sheet` | A sheet row in this source is the same lead, including rows since removed from the sheet. Not used for spin. | `lead_key` |
| `existing_workflow` | Spin: a workflow spin row created on or after the spin cut-off (listed or not) is the same lead; older rows are ignored ([section 17](#17-spin-cut-off-gift-leads-and-history-upload)). KOC → Dhruva uploads: a live workflow row of the section. | `lead_key` (workflow lead id) |
| `existing_added` | An added/imported lead in this source is the same lead, including archived ones. | `lead_key`, `created_at` (ISO 8601 UTC), `archived` |
| `in_file` | Upload/import only: an earlier valid row in the same file or request is the same lead. | `duplicate_of_row` |

```json
{ "reason": "in_file", "duplicate_of_row": 2 }
{ "reason": "existing_sheet", "lead_key": "5f1c0e…" }
{ "reason": "existing_workflow", "lead_key": "101" }
{ "reason": "existing_added", "lead_key": "crm-7", "created_at": "2026-11-14T05:00:00+00:00", "archived": false }
```

**Required fields and empty values (every section).** Only the phone is required (Dhruva → KOC:
only the name; phone numbers are optional, 10 digits each). `N/A`, `NA`, `n/a`, `-`, `--`, `nil`, `none`, `null` and `.` (any case and
spacing) are **empty**, never invalid, in every field. An empty date is allowed; an empty
Created / Submitted / Received / Updated is the upload time. Other unreadable values (an email
without a domain, a date that isn't one, a quantity that isn't a number) stay row errors, as do
invalid phones. Upload dates also accept `YYYY-MM-DD`.

**Across sources (not blocking).** When the phone exists in *other* sources, the row or add
gets `{"type": "other_source", "sources": [...]}` with the sorted source names (for example
`["spin", "wedding"]`). Workflow spin rows on or after the spin cut-off count as `spin`. These rows are still imported.

| Endpoint | Duplicate in this source |
|---|---|
| Single add | `409`, unless `allow_duplicate: true` |
| Edit (any field) | `409` when the edited lead equals another lead |
| Import | Skipped, `status: "duplicate"` |

---

## 5. Access: who sees and edits what

**Logins.** (Dhruva logins never reach these endpoints: see [Users](#12-users-and-vendor-logins).) An admin (`crm_users.role = admin`) sees every lead. A view-only login (`role = viewer`) sees exactly what an admin sees and changes nothing (see [View-only role](#16-view-only-role)). A vendor user
(`role = vendor`) is linked to one vendor in `crm_vendor_users` and sees **only the leads that vendor
is one of the vendors of** (manual, sheet, branch, area or partner rules, the same as the "Assigned
to" chips), in every source, and only **its own copy** of their CRM details ([section
19](#19-several-vendors-per-lead)). Unassigned leads are visible to admins only.

For a vendor user, other vendors' leads and unassigned leads are never returned: not in lists,
totals, statistics, analytics, filter options or exports. A direct request for one answers
**`404 {"detail": "Lead not found"}`**. Archived leads are hidden the same way.

**`GET /leads/{source}/{lead_key}/crm`:** the lead's CRM details. `404` for a lead the user
can't see.

**`PUT /leads/{source}/{lead_key}/crm`:** send only the fields that change. Per field:

| Field | Admin | Vendor user of the assigned vendor | Other vendor users |
|---|---|---|---|
| `update_status` (`converted`, `not_converted`, `purchased_elsewhere`, `purchased_with_us`, `will_call_back`, `did_not_pick_call`, `interested`, `not_interested`; `null` = Pending), `quoted_amount`, `quoted_date`, `conversion_amount` (rupees, 0–100,000,000) | ✔ | ✔ | **404** |
| `vendor_id` / `vendor_ids` (one / several **active** vendors = manual; `null` / `[]` = automatic; see [section 19](#19-several-vendors-per-lead); an inactive vendor: **422** `This vendor is inactive; choose an active vendor.`; unknown: 404) | ✔ | **403** `Only an admin can assign leads.` | **404** |
| `assigned_to`: `"unassigned"` (manual Unassigned: `vendor_id` cleared, `auto_assign = false`, no automatic rule ever assigns it, the vendor stops seeing it) or `"automatic"` (back to the automatic rules) | ✔ | **403** | **404** |
| `notes` | ✔ | ✔ | **404** |
| `follow_up_date` (`YYYY-MM-DD` or `null`) | ✔ | ✔ | **404** |

- `updated_by` records the login that made the last change (admin or vendor).
- `interest` and `converted` were replaced by `update_status`: sending either answers **422**
  (`interest was replaced by update_status (…)`), and nothing is saved.
- The answer (and every list row's `crm` object) has `update_status` and `conversion_amount`;
  `interest`, `converted` and `converted_at` are gone.
- Setting `vendor_id` to `null` also switches a lead uploaded as unassigned to automatic
  assignment.
- A lead manually assigned to a vendor that is later made inactive keeps showing that vendor's name
  (`vendor_source: "manual"`); automatic rules only use active vendors. For the Assigned to dropdown,
  `GET /vendors` lists active vendors (each with `is_active`); `?include_inactive=true` adds the
  inactive ones (`is_active: false`) so a screen can show or hide them.
- **Vendors management** (`/api/v1/vendors`, admin; view-only logins read): `GET` (active vendors;
  `include_inactive=true` for all) returns every vendor's details plus `is_active`, `lead_count`
  (leads assigned to it now across the four KOC → Vendors sources, by the lists' rules) and
  `vtk_lead_count` (its Vendor → KOC leads). `POST` creates (`{name, …}`), `PATCH /{id}` renames and
  activates / deactivates (`is_active`); names are unique ignoring case and surrounding spaces (409).
  Both answer the vendor with its counts. Deactivating keeps existing manual assignments (the lead
  keeps showing the vendor); automatic rules simply stop choosing it, and it can't be chosen again
  until reactivated.
- **Who updated the CRM details:** every lead's `crm` object (and `GET`/`PUT …/crm`) has
  `updated_by_name`: who last saved them ("Deleted user" when that login is gone; `null` when nobody
  did yet). Visible to every role that sees the lead.
- `vendor_id` and `assigned_to` together, or another `assigned_to` value, answer **422**. An
  `assigned_to` change is logged in the activity as `assigned`, field `assigned_to`, old and new
  values such as `Phodeo` → `Unassigned` → `Automatic`. The answer has `vendor: null` and
  `auto_assign: false` while the lead is Unassigned.
- A `crm-` key with no matching added/imported lead in `{source}` answers `404` (all sources).
  Workflow ids and sheet keys need no lookup.
- The CRM details of every lead are stored in
  `crm_lead_meta(source, lead_key = "crm-…" | workflow id | sheet key)`, never on the lead.

---

## 6. Changes to the existing endpoints

**Opened to vendor users, limited to their own leads:**

| Endpoint | Vendor users get |
|---|---|
| `GET /spin-leads` | Their spin leads (live workflow rows and CRM-added). `vendor_id` is ignored. |
| `GET /spin-leads/filter-options`, `/whatsapp-leads/filter-options`, `/wedding-leads/filter-options`, `/wedding-plans/filter-options` | Dropdown values counted over their leads; no vendors (see [Lead list filters](#10-lead-list-filters)). |
| `GET /whatsapp-leads`, `/wedding-leads`, `/wedding-plans` | Their leads. |
| `GET /spin-leads/stats`, `/whatsapp-leads/stats`, `/wedding-leads/stats`, `/wedding-plans/stats` | Numbers over their leads. |
| `GET /analytics/overview` | Built from their leads only, for the period asked (see [Dashboard](#9-dashboard-date-filter)). |
| `GET /leads/{source}/{lead_key}/crm`, `PUT …/crm` | See [Access](#5-access-who-sees-and-edits-what). |
| `GET /crm-leads/{source}/export` | Their list. |
| `GET /vendors` | Only their own vendor. |
| `GET /branches` | `{id, name, code, city, is_active}` per branch: no vendors, no lead counts. |
| `GET /auth/me` | Adds `"vendor": {"id": 2, "name": "Phodeo"}` (`null` for admins) and `"sources"` (see below). |

**Admin only (`403` for vendor users):** every other `/crm-leads` endpoint (fields, template,
preview, import, add, get, edit, archive, unarchive), `POST`/`PATCH /vendors`,
`GET /vendors/stats`, `POST`/`PATCH /branches`, `POST /branches/import`, `/sheets/*`,
`/read-db/*`, `/users`.

**List rows:** whatsapp, wedding and wedding planner items have `origin` (`sheet`, `added`,
`imported`); spin items have `origin` (`workflow`, `added`, `imported`). Added/imported spin leads
(not archived) and the workflow leads are sorted together ([newest first by
default](#24-default-order-of-the-lists-newest-first)); paging and `total` cover both. Each
item's `crm` object has `auto_assign` (`false` for leads uploaded unassigned).

---

**`GET /vendors/stats` (admin):** per vendor `leads` (and the same as `total`), `pending` and a count for each of the 8
update values (`converted`, `not_converted`, `purchased_elsewhere`, `purchased_with_us`,
`will_call_back`, `did_not_pick_call`, `interested`, `not_interested`), `quoted` / `quoted_value` (leads with a quote and
their sum), `converted_value` (the sum of conversion amounts), `conversion_rate` (`converted` of
`leads`, %) and `by_source`. The old `other` and `follow_up` counts are gone. `pending` and the 8
counts add up to `total` (an unknown Update value counts as `pending`).

## 7. Limits

| What | Limit | When exceeded |
|---|---|---|
| Upload file size | 5 MB | `400` |
| Rows per upload (non-empty rows after the header) | 5,000 | `400` |
| Columns read per upload | 200 (extra columns ignored) | |
| `sheet_name` | 31 characters | `422` |
| Rows per import request | 5,000 | `422` |
| Rows per export | 50,000 | `400` with the actual count |
| Text fields | `max_length` per field (see [Fields per source](#2-fields-per-source)) | Row/field error |

---

## 8. File downloads: filenames and CORS

`template` and `export` send the file name in `Content-Disposition`:

```
Content-Disposition: attachment; filename="wedding_planner-leads-2026-11-14.xlsx"
```

- Names are `<source>-leads-YYYY-MM-DD.<ext>` (export) and
  `<source>-leads-template-YYYY-MM-DD.<ext>` (template), using **today's date in IST**.
- The API sends `Access-Control-Expose-Headers: Content-Disposition`, so browser code on an
  allowed origin (`CORS_ORIGINS` in the backend settings) can read it.
- Requests need the bearer token, so download with `fetch`, not a plain link:

```js
const res = await fetch(`${API}/api/v1/crm-leads/wedding/export?format=xlsx&search=${q}`, {
  headers: { Authorization: `Bearer ${token}` },
});
if (!res.ok) throw new Error((await res.json()).detail);       // e.g. the 50,000-row limit
const disposition = res.headers.get("Content-Disposition") ?? "";
const name = /filename="([^"]+)"/.exec(disposition)?.[1] ?? "export.xlsx";
const url = URL.createObjectURL(await res.blob());
Object.assign(document.createElement("a"), { href: url, download: name }).click();
URL.revokeObjectURL(url);
```

---

## 9. Dashboard: date filter

`GET /analytics/overview` takes a period. So do the lists the Dashboard also calls
(`GET /spin-leads`, `/whatsapp-leads`, `/wedding-leads`, `/wedding-plans`), but for those it's
optional. Admins and vendor users; vendor users only ever get their own leads.

### Parameters

| Query | Format | Meaning |
|---|---|---|
| `date_from` | `YYYY-MM-DD` | First day of the period (India calendar day), included |
| `date_to` | `YYYY-MM-DD` | Last day, included |
| `period` | `all` | Dashboard only: **all time**, instead of `date_from` / `date_to` (see below) |
| `sources` | comma-separated | Dashboard only: the sources **Top cities** is computed over (see [Top cities sources](#top-cities-sources-sources)) |

- **Defaults:** with neither date, `/analytics/overview` covers the **last 30 days including
  today**; the four lists apply **no filter** (the list pages are unchanged).
- **One date** (only `date_from` or only `date_to`): that single day. For a single day you can also
  send the same date twice.
- **IST days:** a day runs from 00:00 IST, which is 18:30 UTC the day before. A lead at 23:30 IST
  on 15 Nov counts on the 15th; one at 00:30 IST on 16 Nov (19:00 UTC on the 15th) counts on the 16th.
- **400 errors**, with the reason in `detail`:

| Case | `detail` |
|---|---|
| Not a valid date | `date_from must be a date like 2026-11-16 (YYYY-MM-DD)` |
| `date_from` after `date_to` | `date_from must be on or before date_to` |
| More than 366 days, both ends counted | `The period can be at most 366 days (this one has 367)` |
| A date after today (IST) | `Dates can't be in the future (today is 2026-11-16 in India)` |
| `period=all` with `date_from` or `date_to` | `Use either period=all or date_from / date_to, not both` |
| `period` other than `all` | `period must be "all" (or leave it out and send date_from / date_to)` |

### All time (`period=all`)

- **What's counted:** every number covers all the leads the viewer can see, including leads with
  no arrival date.
- **`period`:** `date_from` is the earliest arrival date among those leads and `date_to` is today.
  `days` counts both ends, `all_time` is `true`, `previous` is `null`, and `granularity` is `"month"`.
- **No comparison:** `previous_period` and `change_pct` are `null`.
- **`trend`:** one point per calendar month, from the first lead's month to the current month
  (`{date: YYYY-MM-01, end: last day of the month, or today}`).
- **Limits:** the 366-day limit doesn't apply. Results are cached per viewer like any other period.
- **Lists:** they need no parameter for all time. Without `date_from` / `date_to`, the lists,
  exports and stats already cover every lead, and their totals equal the all-time `totals`.

### When a lead "arrives"

| Source | Arrival date |
|---|---|
| Spin, workflow | `spin_lead.created_at` |
| Spin, added/imported | `crm_spin_leads.created_at`: the entry time, or the uploaded "Created" |
| International, Wedding | `submitted_at`: the sheet's time; for added/imported leads the entry time or the uploaded "Submitted". When it is blank (the sheet's timestamp is empty or can't be read): `first_seen_at`, when the CRM first saw the row |
| Wedding planner | `updated_in_sheet_at`: the sheet's "Last updated"; for added/imported plans the entry time or the uploaded "Updated" |

A planner visitor who continues a plan later moves it to that later day; the sheet has no
separate "submitted" time. International and Wedding leads always have an arrival time (the
`first_seen_at` fallback, since 2026-12-03); the same arrival is used by the lists' "Newest first",
their `date_from` / `date_to` filter and `last_7_days`.

### KPIs: the same everywhere, adding up to total

Every lead screen's stats and dashboards return a `kpis` object with the same core keys, computed
the same way over the leads they cover (`app/services/kpis.py`):

```json
{"total": 120, "pending": 57, "interested": 14, "will_call_back": 10, "did_not_pick_call": 3, "not_interested": 9,
 "purchased_elsewhere": 12, "purchased_with_us": 5, "converted": 6, "not_converted": 4,
 "quoted_count": 11, "quoted_total": 1650000, "converted_pct": 5.0, "conversion_count": 5, "conversion_total": 720000}
```

| Key | Meaning |
|---|---|
| `total` | Leads counted |
| `pending` | No Update yet (Pending: `update_status` empty, or no CRM details at all). An Update value outside the 8 below (old data) is counted here too |
| `interested`, `will_call_back`, `did_not_pick_call`, `not_interested`, `purchased_elsewhere`, `purchased_with_us`, `converted`, `not_converted` | Leads with that Update. The four added on 2026-12-03 are `will_call_back`, `purchased_elsewhere`, `purchased_with_us` and `not_converted`; `did_not_pick_call` was added on 2026-12-04 ([section 27](#27-update-did-not-pick-call)) |
| `quoted_count`, `quoted_total` | Leads with a quoted amount, and their sum (rupees) |
| `converted_pct` | `converted`, % of `total`, 1 decimal, `null` with no leads |
| `conversion_count`, `conversion_total` | Leads with a conversion amount, and their sum (rupees) |

**They add up:** `pending + interested + will_call_back + did_not_pick_call + not_interested +
purchased_elsewhere + purchased_with_us + converted + not_converted = total` (9 counts), in every block that has them:

- every `kpis` (all list stats, `/analytics/overview` `kpis` and each `outcomes.<source>`,
  `/analytics/vendor-to-koc`, `/analytics/dhruva`, `/analytics/koc-to-dhruva`);
- every `by_status` (Vendor → KOC and Dhruva stats, the Vendor → KOC, Dhruva and KOC → Dhruva
  dashboards): the 9 keys, adding up to the block's `total` / `received`;
- the Vendor → KOC dashboard's `per_vendor` rows and `dhruva` summary, and `GET /vendors/stats`
  per vendor: each has `total` (= `leads` / `received`) and the 9 counts.

A lead with several vendors counts once, with its overall Update ([Several vendors per
lead](#19-several-vendors-per-lead)); a vendor login's numbers use its own copy. Already with KOC
(`/already-with-koc/stats`) counts uploads, not Updates, and is not part of this.

Dashboard `kpis` and overview outcomes also include `conversion_amount_count` and
`conversion_amount_total`: converted leads with a conversion amount and the sum for those same
leads, within the period. Existing `conversion_count` / `conversion_total` retain their meaning.

The 4 sources read Update and the amounts from `crm_lead_meta` (a lead without CRM details is
Pending, without amounts); Vendor → KOC from its own columns.

| Where | Covers |
|---|---|
| `GET /spin-leads/stats`, `/whatsapp-leads/stats`, `/wedding-leads/stats`, `/wedding-plans/stats` | The list's leads for the same filters (vendor users: their own) |
| `GET /vendor-to-koc/leads/stats` | The same filtered Vendor → KOC leads (vendors: their own) |
| `GET /analytics/overview` | `kpis`: every source combined, the period's leads. Dashboard-only `quotes_count` is amount-only and `hot_count` counts hot leads; `outcomes.<source>` has those counts per source, all following the date period. `conversion_amount_count` / `conversion_amount_total` count and sum amounts only for converted leads with an amount. Wedding + Wedding planner subtotal can be summed from those two source outcomes |
| `GET /analytics/vendor-to-koc` | Period's Vendor → KOC leads (admins: all; vendors: their own); dashboard `kpis` adds amount-only `quotes_count`, date-filtered `hot_count`, and the converted-with-amount count and matching amount total |
| `GET /analytics/dhruva` | Dhruva leads received in the period; dashboard `kpis` includes the converted-with-amount count and matching amount total |

### Top cities sources (`sources`)

`GET /analytics/overview` and `GET /analytics/vendor-to-koc` take an optional `sources`: a
comma-separated list of `spin`, `whatsapp`, `wedding`, `wedding_planner`, `vendor_to_koc`, `dhruva`,
`koc_to_dhruva`
(the same parsing and validation as `GET /reminders/follow-ups`: spaces and capitals are ignored).
Only the Top cities fields (`top_cities`, `top_cities_sources`, `top_cities_no_city`,
`top_cities_no_city_by_source`) follow it; every other number is unchanged.

| Endpoint | Default (no `sources`) |
|---|---|
| `/analytics/overview` | `spin,wedding,wedding_planner` |
| `/analytics/vendor-to-koc` | `vendor_to_koc` |

- `whatsapp` (country only) and `dhruva` (venue only) are accepted but have no city, so they never
  appear in `top_cities_sources`; `?sources=whatsapp` gives `top_cities: []`, `top_cities_sources: []`.
- `top_cities_sources` lists the included sources in the order `spin`, `wedding`, `wedding_planner`,
  `vendor_to_koc`. Spin is left out when the workflow database can't be read.
- Vendor logins: on the overview every source covers only their own leads (`vendor_to_koc`: their
  vendor's leads). On `/analytics/vendor-to-koc` they still get no Top cities fields; `sources` is
  validated but changes nothing for them.
- Results are cached per viewer, period **and** source selection (`spin,wedding` and `wedding,spin`
  share one entry).
- **400 errors:** `sources must be a comma-separated list of: spin, whatsapp, wedding, wedding_planner, vendor_to_koc, dhruva, koc_to_dhruva`
  (empty list such as `?sources=,`), or `Unknown source(s): <names>. Allowed: spin, whatsapp, wedding, wedding_planner, vendor_to_koc, dhruva, koc_to_dhruva`.

### What each number covers (`/analytics/overview`)

**Sources:** the answer has `sources` (the same list as `GET /auth/me`). For vendor logins only those
sources appear in `totals`, `new_in_period`, `previous_period`, `change_pct`, `this_week`,
`last_week`, `outcomes`, `source_mix`, `trend`, `upcoming_by_month` and
`top_cities_no_city_by_source`; Top cities uses only those of the requested `sources` (others are
left out quietly, `vendor_to_koc` stays). `all` is unchanged. Admins and view-only: all four.

**Every number follows the period:** it counts only leads that arrived in it. The only exception is
`this_week` / `last_week`, kept with their original meaning for the current screen.

| Field | Screen | Covers |
|---|---|---|
| `totals` (per source, `all`) | Total leads, tile counts | Leads that arrived in the period (the same as `new_in_period`) |
| `new_in_period` | New in period, tiles' "+N" | Leads that arrived in the period |
| `previous_period` | Comparison | The same number of days right before `date_from` |
| `change_pct` | % change | `new_in_period` vs `previous_period`, rounded; `null` when the previous period has 0 |
| `kpis` | KPI tiles | [The KPIs](#kpis-the-same-everywhere-adding-up-to-total) over every source's leads of the period (spin left out when the workflow database can't be read) |
| `source_mix` | Source mix, tiles' % bar | `[{source, count, pct}]` of `new_in_period` |
| `trend` | Lead inflow | `[{date, end, <source counts>}]`: one point per day; for periods over 90 days, 7-day buckets starting at `date_from` (the last may be shorter). `period.granularity` says which |
| `photography_budget`, `guests`, `budget_fit`, `repeats` | Budgets & size | Leads that arrived in the period |
| `sharing` | Shared with partners, Partners callout | Wedding and planner leads that arrived in the period. `by_source`: `{wedding, wedding_planner}`, each `{shareable, shared, not_shared}` (they add up to the totals) |
| `top_cities` | Top 10 `[{city, count, by_source}]` | Leads of the [selected sources](#top-cities-sources-sources) (default Spin, Wedding and Wedding planner; vendors: their own leads) that arrived in the period; Spin uses lead city/location or pincode area, never branch fallback. `top_cities_sources` lists the sources actually included. `top_cities_no_city` and `top_cities_no_city_by_source` count blank locations. International country and Dhruva venue are never counted |
| City alias normalization | Top cities | Bangalore/Bengaluru, Hyderabad/Hydrabad/Hyderbad, Gurgaon/Gurugram, Bombay/Mumbai, Madras/Chennai, Calcutta/Kolkata, Mysore/Mysuru, Trivandrum/Thiruvananthapuram, Cochin/Kochi, Pune/Poona; observed `Banglore` and `@Bengaluru` also normalize to Bengaluru |
| City aliases |  | Bangalore/Bengaluru, Hyderabad/Hydrabad/Hyderbad, Gurgaon/Gurugram, Bombay/Mumbai, Madras/Chennai, Calcutta/Kolkata, Mysore/Mysuru, Trivandrum/Thiruvananthapuram, Cochin/Kochi, Pune/Poona; observed `Banglore` and `@Bengaluru` also normalize to Bengaluru |
| `top_countries`, `occasions`, `partners` | Lists | Leads that arrived in the period |
| `upcoming_by_month` | Upcoming events by month | Leads that arrived in the period, by event month (from this month) |
| `needs_attention` | Needs attention | `{not_shared, over_budget, total}` among the leads that arrived in the period. `by_source`: `{wedding, wedding_planner}`, each `{not_shared, over_budget, total}` (wedding leads have no budget fit, so their `over_budget` is 0) |
| `outcomes` | CRM results per source | `{spin, whatsapp, wedding, wedding_planner, all}`, each [the KPIs](#kpis-the-same-everywhere-adding-up-to-total) plus `leads` (= `total`, kept for the current screen) over the leads that arrived in the period (all of the viewer's leads for `period=all`). `interested` / `converted`: the Update is "interested" / "converted".  The values come from the CRM details (`crm_lead_meta`) with the same lead keys as the lists, so they equal the list totals for `update_status=interested`, `update_status=not_interested`, `update_status=converted`, `quote=has` and `conversion=has` with the same dates, and each list's stats `kpis`. `spin` is `null` (and left out of `all`) when the workflow database can't be read. Spin covers the live workflow rows and every CRM spin lead |
| Removed | | `average_per_day`, `upcoming_30_days` and `wedding_budget` are no longer returned |
| `this_week`, `last_week` | (current screen) | **Original meaning**, not the period: the last 7 days vs the 7 before. Kept until the screen uses `new_in_period` / `previous_period`, then removed |

Also in the response:
- `period`: `{date_from, date_to, days, all_time, previous: {date_from, date_to} | null, granularity: "day" | "week" | "month"}`
- `not_filtered`: `[]` (kept for compatibility; every number follows the period)

**Caching:** results are cached per viewer and period. Vendor logins of the same vendor share
their vendor's entry, and `refresh=true` clears the cache.

### The lists (`/spin-leads`, `/whatsapp-leads`, `/wedding-leads`, `/wedding-plans`)

With `date_from` / `date_to`, only leads that arrived in the period are listed and counted, using
the same arrival dates, IST days and validation as above. Without them, nothing changes. The
exports and stats take the same parameters (see [Lead list filters](#10-lead-list-filters)).

---

## 10. Lead list filters

`GET /spin-leads`, `/whatsapp-leads`, `/wedding-leads` and `/wedding-plans` take the parameters
below. The same parameters work on:
- each source's export (`GET /crm-leads/{source}/export`);
- the stats endpoints (`GET /spin-leads/stats`, `/whatsapp-leads/stats`, `/wedding-leads/stats`,
  `/wedding-plans/stats`), whose numbers are all computed over the filtered leads. Each has
  [`kpis`](#kpis-the-same-everywhere-adding-up-to-total); the sheet sources keep their other numbers
  (`last_7_days`, `upcoming_events`, …). Spin's returns `{total, kpis}`.

A list, its export and its stats share one filter definition, so for the same parameters the list
`total`, the export's rows and the stats `total` are always equal.

**Combining:** different parameters combine with AND; repeated values of one parameter
(`?update_status=interested&update_status=pending`) combine with OR. Vendor users only ever get their own
leads, whatever they send.

### Parameters

✔ = available for that source.

| Parameter | Spin | International | Wedding | Planner | Meaning |
|---|---|---|---|---|---|
| `hot` | yes / no | yes / no | yes / no | yes / no | Whether the lead is marked hot; workflow Spin rows use the CRM hot flag sidecar |
| `follow_up` | `due`, `overdue`, `today`, `upcoming` | same | same | same | Follow-up date relative to today (IST); no-date and closed leads do not match |
| `search` | ✔ | ✔ | ✔ | ✔ | Any case, partial: name, email and city where the source has them, and the phone by its digits (`+91 98450` finds `919845…`); results **ranked**, the sort is ignored while searching ([section 23](#23-search-in-lead-lists)). Spin: every visible text field and the branch's city. International: phone, country and event-date text. Wedding: name, email, city, occasion, leads shared. Planner: name, email, city, plan ID, traditions, leads shared |
| `date_from`, `date_to` | ✔ | ✔ | ✔ | ✔ | Arrival date, IST days, inclusive (see [Dashboard](#9-dashboard-date-filter)) |
| `event_from`, `event_to` | ✔ | ✔ | ✔ | ✔ | Event date, `YYYY-MM-DD`, inclusive. Spin: occasion date. International and Wedding: the event date when it reads as a date (text such as "April 2027" never matches). Planner: wedding date (first day, else the 1st of the month) |
| `upcoming_days` | ✔ | ✔ | ✔ | ✔ | Event from today (IST) to today + N, N from 1 to 366 |
| `vendor_id` (repeatable) | ✔ | ✔ | ✔ | ✔ | Assigned to, exactly as the "Assigned to" chip. **Admins only**; ignored for vendor users |
| `unassigned=true` | ✔ | ✔ | ✔ | ✔ | No vendor. Admins only. With `vendor_id`: either |
| `update_status` (repeatable) | ✔ | ✔ | ✔ | ✔ | `converted`, `not_converted`, `purchased_elsewhere`, `purchased_with_us`, `will_call_back`, `did_not_pick_call`, `interested`, `not_interested`, `pending` (no update yet) |
| `quote` | ✔ | ✔ | ✔ | ✔ | Quoted amount: `has`, `none`, `gt:<amount>` (more than), `lt:<amount>` (less than), in rupees |
| `conversion` | ✔ | ✔ | ✔ | ✔ | Conversion amount: same values as `quote` |
| `origin` (repeatable) | `workflow`, `added`, `imported` | `sheet`, `added`, `imported` | same | same | Where the lead came from |
| `also_in` | ✔ | ✔ | ✔ | ✔ | `yes` / `no`: the phone also exists in another source or in Vendor → KOC that the viewer may see (see [Cross-source duplicates](#cross-source-duplicates-also_in)); other values: 422 |
| `branch` | ✔ | | | | Branch id |
| `pincode` | ✔ | | | | Pincode starts with |
| `budget` | ✔ | | | | Exact budget value, e.g. `10-20` |
| `country` | | ✔ | | | Exact country |
| `occasion` | | | ✔ | | Exact occasion |
| `shared_with` | | | ✔ | ✔ | Partner name, or `__none__` for not shared |
| `hide_repeats=true` | | | ✔ | | Leave out repeat submissions |
| `fits_budget` | | | | ✔ | `true` / `false` |
| `last_step` | | | | ✔ | The planner step, e.g. `pdf` |
| `city` | | | ✔ | ✔ | City contains, ignoring case (`Hyderabad` finds "Shamirpet, Hyderabad"). Planner: wedding city |
| `budget_min`, `budget_max` | | | ✔ | ✔ | Inclusive, rupees. Wedding: the budget amount; Planner: the total budget |
| `guests_min`, `guests_max` | | | | ✔ | Inclusive total guests |
| `page`, `page_size`, `sort`, `order` | ✔ | ✔ | ✔ | ✔ | Paging (lists) and sort (lists and exports). `page_size`: 10, 25, 50 or 100, default 10; anything else answers 422 (`page_size must be one of 10, 25, 50, 100`). Responses keep `total` |

### Errors (400)

| Case | `detail` |
|---|---|
| Bad `quote` / `conversion` | `quote must be has, none, gt:<amount> or lt:<amount> (e.g. gt:50000)` (`conversion must be …`) |
| Bad `update_status` | `update_status must be one of: converted, …, pending` |
| The old `interest` / `converted` filters | `interest and converted were replaced by update_status (…)` |
| `event_from` after `event_to` | `event_from must be on or before event_to` |
| `upcoming_days` with `event_from` / `event_to` | `Use either upcoming_days or event_from / event_to, not both` |
| `upcoming_days` outside 1–366 | `upcoming_days must be between 1 and 366` |
| Event date not `YYYY-MM-DD` | `event_from must be a date like 2026-12-20 (YYYY-MM-DD)` |
| `origin` not available for the source | `origin 'workflow' doesn't exist for International leads; use sheet, added, imported` |
| A minimum above its maximum | `budget_min must not be more than budget_max` (also guests) |
| Arrival dates | As in [Dashboard](#9-dashboard-date-filter) |

### Cross-source duplicates (`also_in`)

Every lead in the 6 lists (`GET /spin-leads`, `/whatsapp-leads`, `/wedding-leads`, `/wedding-plans`,
`/vendor-to-koc/leads`, `/dhruva/leads`) has `also_in`: the **other** places where the same phone
exists.

```json
"also_in": [
  {"source": "spin", "count": 1},
  {"source": "whatsapp", "count": 1},
  {"source": "vendor_to_koc", "count": 2, "vendors": ["OHP", "Phodeo"]}
]
```

- **Places:** `spin` (workflow rows on or after the spin cut-off, and CRM spin leads), `whatsapp`, `wedding`, `wedding_planner`,
  `vendor_to_koc`, `dhruva` and `koc_to_dhruva` (admins and view-only only; see [KOC → Dhruva](#18-koc--dhruva)), always in that order. A lead's own source is never listed (duplicates inside one
  source are the [duplicate check](#4-duplicates)'s job). Empty list: the phone is nowhere else.
- **Matching:** by E.164 phone (`phone_e164`; Vendor → KOC's 10-digit numbers as `+91…`; Dhruva:
  **every** phone number of the lead, so a Dhruva lead is found by any of them, and a lead found
  through several of a Dhruva lead's numbers counts once). Archived and removed rows count, like the upload duplicate
  check. This cross-source matching remains phone-only; it is separate from Dhruva's same-source
  duplicate rule in section 13.
- **`count`:** how many leads in that place. **`vendors`** (Vendor → KOC, admins only): the names
  of the vendors who sent that phone.
- **Vendor logins** only get places they can see themselves: their own leads in the other sources
  (the same assignment as the lists; archived leads aren't theirs to see) and their own Vendor → KOC
  leads. Other vendors' and unassigned leads are never counted, and `vendors` is left out. They
  never see `dhruva`.
- **Dhruva leads** are shown to admins only: in every other list (`dhruva`) and, on Dhruva leads,
  every other section. **Dhruva logins** don't see other sections, so their `also_in` is always
  empty and `also_in=yes` finds nothing.
- **Cost:** computed per page, one query per source (plus the workflow database for spin).
- **Filter `also_in=yes|no`** on all 6 lists, their stats and their exports: the same rule over
  the whole source, so `also_in=yes` rows always have a non-empty `also_in`. If the workflow
  database can't be read, spin workflow leads are left out of `also_in` (a warning is logged).

### Filter options (dropdown values)

| Endpoint | Returns |
|---|---|
| `GET /spin-leads/filter-options` | `budgets`, `pincodes`, `has_branch` / `has_pincode` / `has_budget` (as before), plus `branches` (`[{id, name, count}]`), `origins`, `updates`, `vendors`, `other_services` (each Other wedding service) |
| `GET /whatsapp-leads/filter-options` | `countries`, `origins`, `updates`, `vendors` |
| `GET /wedding-leads/filter-options` | `occasions`, `cities`, `shared_with` (including `__none__`), `origins`, `updates`, `vendors` |
| `GET /wedding-plans/filter-options` | `cities`, `last_steps`, `shared_with` (including `__none__`), `origins`, `updates`, `vendors` |

- **Format:** values are `[{value, count}]`, most common first. Counts are over all the leads the
  viewer may see (vendor users: their own), not narrowed by other selected filters.
- **Cities:** cleaned like the dashboard's Top cities ("Shamirpet, Hyderabad" becomes "Hyderabad"),
  which suits the `city` "contains" filter.
- **`updates`:** `pending` first, then the 7 update values, each with its count (0 included).
- **`vendors`:** `[{id, name}]` of the active vendors for admins; empty for vendor users, since
  vendor filtering is admin-only.

---

## 11. Vendor → KOC

Leads that vendors send to KOC: table `crm_vendor_to_koc_leads`, vendors in `crm_vendors`,
vendor logins linked in `crm_vendor_users`. Ported from the other CRM backend with the same
paths, shapes and rules. Base path: `/api/v1/vendor-to-koc`.

**Who:**
- **Admins** see every vendor's leads (list, stats, export, details), and edit the admin fields
  (`update_status`, `additional_comments`, `follow_up_date`). They **don't add leads**:
  `POST /upload/preview`, `POST /leads/bulk` and `POST /leads` answer
  `403 {"detail": "Only vendor logins can add Vendor → KOC leads"}` for admins (checked before
  the body or file). The template stays available to everyone.
- **Vendor logins** add leads and work only with their own vendor's leads. Their vendor comes from
  the login and is never taken from input: a `vendor_id` they send is ignored. They **see KOC's
  update read-only** (`update_status`, `additional_comments`, `follow_up_date`,
  `status_updated_at`, `status_updated_by_name`) and may filter and sort by it; `PATCH` answers
  403. They never get user ids of admins (`status_updated_by`), other vendors' leads or numbers.
  Another vendor's lead answers 404.
- **A vendor login without a vendor:** `403 {"detail": "This login isn't linked to a vendor."}`.

### Lead rules

| Field | Rule |
|---|---|
| `phone` | **Required.** A 10-digit Indian mobile number starting with 6–9. `+91`, a 12-digit `91…`, a leading `0`, spaces, dashes and a leading `'` (the CSV export's formula guard) are removed. Stored as the 10 digits |
| `name`, `city` | Optional, at most 100 characters |
| `date` (the lead's own date) | Optional. Files: a real date, or text `DD-MM-YYYY` (day first) or `13 Dec 2026` / `13 December 2026` (the export's format). JSON: `YYYY-MM-DD` |
| Duplicates | Since 2026-12-08 **only a row repeating an earlier valid row of the same file** (same phone), skipped in the bulk save. A phone already saved anywhere (this vendor's own leads, another vendor's, Dhruva → KOC, the KOC sources) is **already present** instead ([§21](#21-already-with-koc-upload-check)): not saved, also when its name, date or city differ, and a single add answers 409 `already_with_koc`. Only the phone is required; N/A-like name, date or city are empty. |
| Exported files | An export (CSV or Excel) uploads back unchanged: Name, Date, Phone and City are read, the other columns ignored, and its rows show as already present (`already_with_koc`) for any vendor's login |
| Template example row | The template's example row, uploaded unchanged, is an error (`"This is the example row from the template; delete it"`) |
| `update_status` | `null` (pending), `converted`, `not_converted`, `purchased_elsewhere`, `purchased_with_us`, `will_call_back`, `did_not_pick_call`, `interested`, `not_interested` |
| `source` | `bulk_upload` or `manual` |

### Endpoints

| Method and path | Who | What |
|---|---|---|
| `POST /upload/preview` | vendor | `multipart/form-data`: `file` (`.xlsx` / `.csv`, at most 5 MB and 5,000 rows), `sheet_name` (`.xlsx`, default the first sheet). The vendor comes from the login (a `vendor_id` sent is ignored). Saves nothing. Returns `{rows: [{row, name, date, phone, city, errors, duplicate, already_with_koc}], valid_count, invalid_count, duplicate_count, already_with_koc_count}` (`duplicate`: the phone of an earlier valid row of this file; `already_with_koc`: valid, not a duplicate, and the phone is already saved anywhere: it won't be saved; see [§21](#21-already-with-koc-upload-check)). File too large: 413 |
| `POST /leads/bulk` | vendor | `{leads: [{name, date, phone, city}]}` (at most 5,000). Validates each lead again, saves the valid ones, skips duplicates (an earlier lead of this list with the same phone) and leads already with KOC. Returns `{added, duplicates_skipped, already_with_koc, failed, errors: [{index, field, message}]}` |
| `POST /leads` | vendor | One lead: `{name, date, phone, city}`. 201 with the lead; 409 `{"detail": {"code": "already_with_koc", "message": …}}` when the phone is already saved anywhere, this vendor's own leads included (not saved, recorded, WhatsApp upload summary sent); 422 field errors |
| `GET /leads` | all | The list with [the filters below](#filters-list-stats-and-export), `page`, `page_size` (10, 25, 50 or 100, default 10; others: 422). Returns `{items (each with sl_no), total, page, page_size, pages}` |
| `GET /leads/stats` | all | Header numbers over the same filtered leads: `{total, by_source, by_status (incl. pending), follow_ups_due, kpis}` ([KPIs](#kpis-the-same-everywhere-adding-up-to-total)); admins also `by_vendor` |
| `GET /leads/export` | all | The same filtered leads as a file (`format=xlsx` (default) or `csv`), see [Export](#export-1) |
| `GET /leads/template` | any login | The upload template (`format=xlsx` or `csv`): Name, Date, Phone, City and one example row, dates `DD-MM-YYYY` |
| `GET /leads/{id}` | all | One lead (another vendor's: 404) |
| `PATCH /leads/{id}` | admin | Any of `update_status`, `additional_comments` (≤ 5,000), `follow_up_date`, `quoted_amount`, `conversion_amount` (rupees, 0–100,000,000). Vendors: 403. Only the fields sent change; `null` clears one (`update_status: null` = back to pending). Records `status_updated_by` / `status_updated_at` |
| `GET /vendors` | admin | Every vendor (active and inactive) with `lead_count`: `[{id, name, is_active, lead_count}]` |
| `POST /vendors` | admin | `{name}`. 409 if the name exists, ignoring case. The vendor gets this CRM's defaults (no areas, not fallback, priority 100); edit them on the Vendors page (`PATCH /api/v1/vendors/{id}`) |
| `PATCH /vendors/{id}` | admin | `{name?, is_active?}`. 409 on a duplicate name |
| `PUT /vendors/{vendor_id}/users/{user_id}` | admin | Links an existing vendor login to a vendor, or moves it. Returns `{user_id, vendor_id, vendor_name}`. 400 if the user isn't a vendor login |

**Lead object:**
- Everyone gets `id, vendor_id, vendor_name, lead_date, name, phone, city, source, created_by,
  created_at, updated_at, update_status (null = pending), additional_comments, follow_up_date,
  quoted_amount, conversion_amount (rupees, null = not set), status_updated_at,
  status_updated_by_name` (the name of who last changed the update or the amounts) and
  `created_by_name` (who added the lead). Both are visible to every role that sees the lead (admins,
  view-only, the vendor); "Deleted user" when that login was deleted, `null` when nobody is set.
- Admins also get `status_updated_by` (that login's user id).

### Filters (list, stats and export)

`GET /leads`, `GET /leads/stats` and `GET /leads/export` share one filter definition. For the
same parameters, the list `total`, the stats `total` and the export's rows are equal.

| Parameter | Who | Meaning |
|---|---|---|
| `search` | all | Name, city or phone (also by its digits: `+91 98450 12345`), any case, partial; results ranked, the sort is ignored ([section 23](#23-search-in-lead-lists)) |
| `date_from`, `date_to` | all | **Arrival** (`created_at`), IST days, inclusive. The rules of the other lists: one date = that day, no future dates, at most 366 days (400 otherwise) |
| `lead_date_from`, `lead_date_to` | all | The lead's own date, inclusive (400 if from is after to) |
| `vendor_id` (repeatable) | admin; ignored for vendors | |
| `update_status` (repeatable, incl. `pending`) | all | |
| `follow_up_from`, `follow_up_to` | all | Follow-up date range (400 if from is after to) |
| `follow_up_due=true` | all | Follow-up date today or earlier, open leads only (not converted, not converted, purchased elsewhere, purchased with us or not interested) |
| `city` | all | Contains, ignoring case |
| `source` (repeatable) | all | `bulk_upload` / `manual` |
| `hot` | all | `yes` / `no`: marked hot or not hot |
| `quote` | all | `has`, `none`, `gt:<amount>` or `lt:<amount>` on `quoted_amount` |
| `conversion` | all | `has`, `none`, `gt:<amount>` or `lt:<amount>` on `conversion_amount` |
| `also_in` | all | `yes` / `no`: the phone also exists in one of the 4 sources (vendors: their own leads there); see [Cross-source duplicates](#cross-source-duplicates-also_in). List items carry `also_in` |
| `sort`, `order` | all | `created_at` (default), `updated_at`, `lead_date`, `name`, `city`, `phone`, `vendor_name`, `update_status`, `follow_up_date`, `is_hot` (hot first). Empty values last |

### Export

`GET /leads/export?format=xlsx|csv` exports every lead matching the filters, in list order,
with no paging (50,000 at most; 400 above that).

- **Columns:**
  - Admins: Sl. No, Vendor, Date, Name, Phone, City, Update, Additional comments, Follow-up date,
    Quoted amount, Conversion amount, Updated by, Updated at, Hot.
  - Vendor logins: the same **without Vendor** (their own leads only). Updated by is a name, never
    an email.
- **Formats**, as this CRM's list screens and the other exports:
  - dates `13 Dec 2026` (Excel date cells, `dd mmm yyyy`);
  - date-times `14 Nov 2026, 10:30 am` in IST;
  - phones `+91XXXXXXXXXX` as text;
  - amounts as rupees: Excel number cells with a ₹ format (`₹1,50,000`), CSV plain numbers (`150000`);
  - Update as readable labels (`Pending`, `Converted`, `Already purchased with us`…).
- **Formula safety:** text never becomes a formula; in CSV, text starting with `=`, `+`, `-`, `@`
  gets a leading `'`.
- **File:** `Content-Disposition: attachment; filename="vendor_to_koc_leads_YYYY-MM-DD.xlsx"`
  (vendor logins: `<vendor>_leads_…`), with `Cache-Control: no-store`.

### Dashboard: `GET /api/v1/analytics/vendor-to-koc`

The same period rules as `/analytics/overview` ([Dashboard](#9-dashboard-date-filter)):
`date_from` / `date_to` (IST), `period=all`, the default last 30 days, the previous period, and the
same 400 errors. A lead's arrival date is its `created_at`. Optional `sources` picks the Top cities
sources (default `vendor_to_koc`; see [Top cities sources](#top-cities-sources-sources)). Results are
cached per viewer, period and source selection.

| Field | Who | Covers |
|---|---|---|
| `period` | all | As in the overview (`granularity` day / week / month) |
| `received` | all | Leads that arrived in the period |
| `change_pct` | all | `received` vs the previous period; `null` for all time or with 0 before |
| `kpis` | all | [The KPIs](#kpis-the-same-everywhere-adding-up-to-total) over the period's leads (vendors: their own). `average_per_day` was removed |
| `inflow`, `inflow_vendors` | all | Points `{date, end, total, vendors: {"<vendor id>": n}}` plus the vendor legend `[{id, name}]` |
| `previous_received` | admin | Leads in the previous period |
| `pending`, `converted`, `converted_pct`, `purchased_with_us` | all | Over the period's leads (`converted_pct` of `received`, 1 decimal) |
| `by_status` | all | `pending` plus every status; adds up to `received` |
| `per_vendor` | admin | `[{vendor_id, vendor_name, is_active, leads, total (= leads), pending, interested, will_call_back, did_not_pick_call, not_interested, purchased_elsewhere, purchased_with_us, converted, not_converted, converted_pct, average_days_to_update}]` (the 9 counts add up to `total`) for **every active vendor** (zeros, and `null` rates, when it has no leads in the period) plus inactive vendors with leads in the period (`is_active: false`); most leads first, then by name. `average_days_to_update` is the average days from `created_at` to `status_updated_at`, over leads with a status |
| `dhruva` | admin | Dhruva as a partner: `{received, total (= received), pending, interested, will_call_back, did_not_pick_call, not_interested, purchased_elsewhere, purchased_with_us, converted, not_converted}` over the Dhruva → KOC leads received in the period (archived left out; `pending` = no Update; the 9 counts add up to `total`) |
| `funnel` | all | `{received, updated (has a status), engaged (interested, will call back or converted), converted}`; `purchased_with_us` is separate |
| `top_cities`, `top_cities_sources`, `top_cities_no_city`, `top_cities_no_city_by_source`, `by_source` | admin | Top cities covers the period's leads of the selected `sources` (default Vendor → KOC only, every vendor); `top_cities_sources` lists the sources included |
| `latest` | admin | The 6 newest leads of the period (lead objects) |
| `follow_ups_due` | all | **Not limited to the period:** open leads with a follow-up date today or earlier |
| `next_follow_ups` | all | **Not limited to the period:** up to 10 open leads by follow-up date, earliest first, overdue included |
| `not_filtered` | all | `["follow_ups_due", "next_follow_ups"]` |

Vendor logins get every "all" field above, **over their own leads only** (follow-ups too); their
lead objects in `next_follow_ups` have no `status_updated_by`. `previous_received`, `per_vendor`,
`dhruva`, `top_cities`, `by_source` and `latest` are left out for them.

---

## 12. Users and vendor logins

- **`POST /api/v1/users`** (admin): a vendor login **needs** `vendor_id`, an active vendor (none:
  422; unknown: 404; inactive: 422 `This vendor is inactive; choose an active vendor.`); an admin,
  Dhruva or view-only login with `vendor_id` gets 422. Email taken: 409.
- **View-only logins** (`role: "viewer"`, shown as "View only"; created by admins with
  `POST /api/v1/users`, no `vendor_id`) read everything an admin reads and change nothing: see
  [View-only role](#16-view-only-role).
- **Dhruva logins** (`role: "dhruva"`, created by admins with `POST /api/v1/users`; several are
  allowed, no `vendor_id`) only use the Dhruva leads section (`/api/v1/dhruva/*`,
  `/api/v1/analytics/dhruva`). Every other endpoint answers
  `403 {"detail": "Dhruva logins can only use the Dhruva leads section."}`: the 4 sources,
  Vendor → KOC (template too), `/analytics/overview`, `/analytics/vendor-to-koc`, vendors,
  branches, users, sheets. Still open to them: `/auth/*` (login, refresh, logout, `me`) and
  `GET /users/{their own id}`. A test walks every route to keep it that way.
- **`UserRead`** (`POST` / `GET /api/v1/users`, `GET /api/v1/users/{id}`) includes `vendor_id` and
  `vendor_name` (`null` for admins and unlinked logins). `GET /api/v1/users` orders by id and takes
  `skip` (≥ 0) and `limit` (1–200).
- **`GET /api/v1/auth/me`** returns `vendor_id` / `vendor_name` as well as `vendor: {id, name}`, and
  `sources`: the KOC → Vendors sources to show, in the order `spin`, `whatsapp`, `wedding`,
  `wedding_planner`. Admins and view-only logins: all four. Vendor logins: those where the vendor has
  at least one visible lead (all time, the same assignment as the lists; cached up to 30 seconds and
  refreshed after every assignment change). Dhruva logins and vendor logins without a vendor: `[]`.
- **`PATCH /api/v1/users/{id}`** (admin) edits a login; send only what changes: `name`, `email`
  (409 `Email already registered` if another login has it, any case), `role` (`admin`, `vendor`,
  `dhruva`, `viewer`), `vendor_id` (required while the role is vendor, an active vendor: unknown 404,
  inactive 422; removed when the role isn't vendor, and 422 if sent then), `password` (a new one,
  8–128 characters, stored hashed), `is_active`. An empty body, a `null` value or an unknown field:
  422. Returns the `UserRead`.
  - A new password, a role change or a block revokes all the login's sessions at once; its access
    tokens stop working on the next request. A blocked login can't log in (401) or refresh.
  - Unblocking lets it log in again; sessions revoked by the block stay revoked.
  - An admin can't change their own role (400 `You can't change your own role`) or block their own
    login (400 `You can't block your own login`); other fields of their own login are fine.
    Unknown user: 404.
- **`DELETE /api/v1/users/{id}`** (admin): 204. Removes the login with its sessions, vendor link,
  notification read marks and its own inbox (notifications addressed to it). 409 for your own login
  (`You can't delete your own login`) and for the last active admin (`You can't delete the last
  active admin`); unknown user: 404. **History stays readable:** lead activity and notifications keep
  the stored name; anything storing only the user id (who created or updated a lead, who saved CRM
  details, who starred a lead) shows **"Deleted user"**. Database:
  `migrations/2026-11-22_users_history_fks.sql` drops those columns' foreign keys to `crm_users`
  (sessions, vendor links, read marks and inbox keep theirs).
- **`DELETE /api/v1/vendor-to-koc/vendors/{vendor_id}/users/{user_id}`** (admin) unlinks a vendor
  login from that vendor: 204. The login stays active but gets 403 on lead endpoints until linked
  again with the `PUT` above. 404 if it isn't linked to that vendor.

### Team page: which endpoint for what

| Need | Endpoint |
|---|---|
| List logins with role, `is_active`, `vendor_id` / `vendor_name` | `GET /api/v1/users` |
| Create a vendor login with its vendor | `POST /api/v1/users` with `role: "vendor"`, `vendor_id` |
| Create a view-only login | `POST /api/v1/users` with `role: "viewer"` (no `vendor_id`) |
| Link or move a login to a vendor | `PUT /api/v1/vendor-to-koc/vendors/{vendor_id}/users/{user_id}` |
| Unlink a login | `DELETE /api/v1/vendor-to-koc/vendors/{vendor_id}/users/{user_id}` |
| Edit name, email, role, vendor, password | `PATCH /api/v1/users/{id}` |
| Block / unblock | `PATCH /api/v1/users/{id}` with `is_active` |
| Delete a login | `DELETE /api/v1/users/{id}` |
| Vendors: list (with lead counts), create, rename, activate / deactivate | `GET /api/v1/vendors?include_inactive=true`, `POST /api/v1/vendors`, `PATCH /api/v1/vendors/{id}` |

---

## 13. Dhruva leads

Dhruva → KOC leads: leads Dhruva logins (`role: "dhruva"`, see [Users](#12-users-and-vendor-logins))
and admins add and upload. Tables `crm_dhruva_leads`, `crm_dhruva_phones` and `crm_dhruva_event_dates`
(schema: `migrations/2026-11-17_dhruva.sql`, then `migrations/2026-11-23_dhruva_to_koc_fields.sql`
and `migrations/2026-11-24_dhruva_phones.sql`). Base
path: `/api/v1/dhruva`. Hot stars use `crm_hot_leads` with `source="dhruva"` and the lead ID as
`lead_key`.

**Who:**

| | Admins | View only | Dhruva logins | Vendor logins |
|---|---|---|---|---|
| See leads (list, details, activity, stats, export, dashboard) | all | all | all | 403 |
| Template | ✔ | ✔ | ✔ (lead columns only) | 403 |
| Upload (preview, bulk save) | ✔ | 403 | ✔ (lead fields only; since 2026-11-30) | 403 |
| Add one lead | ✔ (any field) | 403 | ✔ (lead fields) | 403 |
| Edit lead fields (name, phone numbers, event dates, event type, venue) | ✔ | 403 | ✔ (any lead) | 403 |
| Edit KOC fields (WhatsApp status … follow-up date) | ✔ | 403 | **403** (read-only) | 403 |
| Archive / unarchive | ✔ | 403 | 403 | 403 |
| Mark / unmark hot | ✔ | 403 | ✔ | 403 |

### Fields

| Field (API key) | Template heading | Rule |
|---|---|---|
| `name` | Name | **Required**. Whitespace collapsed; ≤ 200 |
| `phones` | Phone numbers | Optional; **any number of phone numbers**, **10 digits each** (`+91` / `91` / `0` in front, spaces and dashes are dropped; anything else: "Each phone number must have 10 digits (comma-separated)"); ≤ 20. In a cell comma-separated (also `;`, `/`, line breaks): `9845012345, 9845012346`; in the API a list (`["9845012345", "9845012346"]`) or that text. Repeats dropped, order kept. Stored one row per number in `crm_dhruva_phones` (10 digits and `+91…`); the lead's `phone` / `phone_e164` columns keep the first (reminders show it) |
| `event_dates` | Event date | **One or more real dates**, `YYYY-MM-DD`; in a cell comma-separated (`2026-12-04, 2026-12-05`); in the API a list (`["2026-12-04", "2026-12-05"]`) or that text. Sorted, repeats dropped, ≤ 20. Anything else ("Dec 4th", `04-12-2026`, `2026-02-30`): an error. `event_date` (read-only) = the earliest |
| `event_type`, `venue` | Event type, Venue | ≤ 200 / 300 |
| `whatsapp_status` | WhatsApp status | Text ≤ 100 |
| `response` | Response | Text (line breaks kept) ≤ 5,000 |
| `message_sent` | Message sent | Text ≤ 500 |
| `follow_up_notes` | Follow-up notes | Text (line breaks kept) ≤ 5,000 |
| `comments` | Comments | Text (line breaks kept) ≤ 5,000 (column `additional_comments`) |
| `needs_intervention` | Needs Dhruva intervention | Yes / No (`true` / `false` in the API); empty = No |
| `update_status` | Update | The Spin dropdown: a key (`will_call_back`) or its label (`Will call back`), any case; empty / `Pending` = none (`null`). `Didnt pickup call`, `Did not pick`, `Not reachable`, `Non reachable`, `Switched off` = `did_not_pick_call` |
| `quoted_amount`, `conversion_amount` | Quoted amount, Conversion amount | Rupees: `150000`, `1,50,000`, `₹1,50,000`, `1.5 lakh`; ≤ 10,00,00,000 |
| `follow_up_date` | Follow-up date | `2026-11-25`, `25-11-2026` or `25 Nov 2026` |
| `sent_at` | — | **Set by the CRM** when the lead is added or uploaded (the upload time); never edited (sent: 422), not in the template |

N/A-like values (`N/A`, `-`, `nil`, `.` …) are empty everywhere. Lead fields: name … venue. KOC
fields: WhatsApp status … follow-up date (admins only); a KOC field changed records
`status_updated_by` / `status_updated_at`.

**Uploads and single adds** (since 2026-12-08): a **duplicate** is only a lead repeating an earlier
row of the same file or request (`in_file`): **any same phone number** (last 10 digits), or, without a
phone, the same name (any case / spacing) and **first event date** (or both none). A saved lead is
never a duplicate: a phone saved anywhere (any Dhruva lead, archived too; any vendor's Vendor → KOC
lead; the KOC sources) makes the lead **already present** ([§21](#21-already-with-koc-upload-check));
a lead without a phone is already present when a saved Dhruva lead without a phone has the same name
and first event date. Single add: `allow_duplicate` is accepted and changes nothing.

**Edits** (`PATCH`): changed phones, name or event dates are checked against the other saved Dhruva
leads as before (any same phone; without a phone, the same name and first event date; archived too);
409 unless `allow_duplicate: true`.

### Lead object

`id, name, phones (["9845012345", …], in the order saved), phones_e164 (["+919845012345", …]),
event_dates (["YYYY-MM-DD", …]),
event_date (the earliest, or null), event_type, venue, source (manual | bulk_upload), sent_at,
whatsapp_status, response, message_sent, follow_up_notes, comments, needs_intervention,
update_status (null = Pending), quoted_amount, conversion_amount, follow_up_date, status_updated_at,
status_updated_by_name, created_by_name, created_at, updated_at, archived, is_hot` (names are
"Deleted user" when the login was deleted). Admins, view-only and Dhruva logins get
`status_updated_by`; admins and view-only also `created_by`. `GET /leads/{id}` (and the PATCH answer)
adds `activity`: the newest 50 entries (below).

### Activity

Every create and change is logged in `crm_lead_activity` (`source: "dhruva"`, `lead_key` = the id):
`created` (field `lead`, new = the name) for an add or each uploaded lead; `field_changed` for each
changed field (`name`, `phones` as `9845012345, 9845012346`, `event_dates` as `2026-12-04, 2026-12-05`, `event_type`,
`venue`, every KOC field) with `old_value` → `new_value`; `hot_on` / `hot_off`; `archived` /
`unarchived`. Each entry has `actor_name`, `actor_role`, `actor_user_id` and `created_at`. Shown on
the lead (`activity`) and paged at `GET /leads/{id}/activity`.

### Endpoints

| Method and path | Who | What |
|---|---|---|
| `GET /leads/template` | admin, view only, Dhruva | `format=xlsx` (default) or `csv`. Dhruva logins: only the 5 lead columns (Name, Phone numbers, Event date, Event type, Venue) and their example, and no Update / amounts lines on the Instructions sheet. Admins and view only: sheet **Leads** with exactly the 15 headings (Name, Phone numbers, Event date, Event type, Venue, WhatsApp status, Response, Message sent, Follow-up notes, Comments, Needs Dhruva intervention, Update, Quoted amount, Conversion amount, Follow-up date), **every column formatted as Text**, and one example row (uploaded unchanged it's an error: "This is the example row from the template; delete it"); an Instructions sheet |
| `POST /upload/preview` | admin, Dhruva | `multipart/form-data`: `file` (`.xlsx` / `.csv`, ≤ 5 MB, ≤ 5,000 rows), `sheet_name` (`.xlsx`; default the sheet **Leads**, else the first). Saves nothing. Dhruva logins: the same checks, duplicates and counts; the KOC columns are not read (see below). See below |
| `POST /leads/bulk` | admin, Dhruva | `{leads: [{name, phones, event_dates, …}]}` (≤ 5,000; the preview rows' `values`, edited). Checks every lead again, saves the valid ones (`source: bulk_upload`, `sent_at` = now, `created_by` = the login; activity by the login), skips duplicates (in-file repeats) and leads already with KOC. Returns `{added, duplicates_skipped, already_with_koc, failed, errors: [{index, field, message}], ids}`. Dhruva logins: **403** `Only admins can set …` (nothing saved) when any lead sets a KOC field (empty, `null` and Needs intervention No / `false` don't count); only the lead fields are read |
| `POST /leads` | admin, Dhruva | One lead (the fields above plus `allow_duplicate`; KOC fields: admins only, Dhruva logins 403). `sent_at` = now. 201 with the lead; 422 `[{field, message}]`; 409 `{"code": "already_with_koc", "message"}` when one of its phones is already saved anywhere (without a phone: a Dhruva lead with the same name and first event date): not saved, recorded, WhatsApp upload summary sent (`allow_duplicate` changes nothing) |
| `GET /leads/{id}` | admin, view only, Dhruva | One lead (archived too) with `activity`. 404 if unknown |
| `PATCH /leads/{id}` | admin, Dhruva | Only the fields sent change; `null` clears one (not `name`). `phones` and `event_dates`: the full new list (add or remove numbers / dates by sending it). Lead fields: both (changed phones, name or dates are checked for duplicates; 409 unless `allow_duplicate`). KOC fields: admins only (`403 "Only admins can change …"`, nothing saved). `sent_at` / unknown fields: 422. Returns the lead with `activity` |
| `POST /leads/{id}/archive`, `/unarchive` | admin | Archived leads leave the list, stats, export and dashboard but still count as duplicates |

**Upload preview response:**

```json
{
  "sheet": "Leads", "sheets": ["Leads"], "heading_row": 1,
  "columns": {"Name": "name", "Phone numbers": "phones", "Event date": "event_dates", "Update": "update_status"},
  "ignored_columns": ["Hot"],
  "admin_only_columns": [],
  "rows": [
    {"row": 2, "status": "ok", "flags": [], "errors": [], "duplicate": null,
     "values": {"name": "Ravi Kumar", "phones": "9800000002, 9000000002",
                "event_dates": "2026-12-25, 2026-12-26", "update_status": "interested",
                "needs_intervention": "No", "quoted_amount": 45000, "follow_up_date": "2026-11-20"}},
    {"row": 3, "status": "ok", "flags": ["no_phone"]},
    {"row": 4, "status": "duplicate", "duplicate": {"reason": "in_file", "duplicate_of_row": 2}},
    {"row": 5, "status": "error", "errors": [{"field": "phones", "message": "Each phone number must have 10 digits (comma-separated)"}]}
  ],
  "counts": {"total": 4, "valid": 2, "needs_fixing": 1, "duplicates": 1, "already_with_koc": 0, "no_phone": 1,
             "duplicates_by_reason": {"in_file": 1, "existing": 0}}
}
```

(Rows shortened; every row has all the keys and all 15 values.)

- **Headings:** the first row, exactly the template's (any case, spaces and punctuation ignored).
  Other columns (an export's Sl. No, Sent at, Added by, Updated by, Updated at, Hot; an old Phone /
  Alternate phone column) are ignored
  and listed in `ignored_columns` (Sl. No silently). No Name column: 400.
- **Dhruva logins:** the KOC columns (WhatsApp status … Follow-up date) are not read or checked; they
  are listed in `ignored_columns` and in `admin_only_columns` (admins: always `[]`), and each row's
  `values` has the 5 lead fields only. Everything else (statuses, duplicates, errors, counts) as for admins.
- **Rows:** empty rows are skipped; `row` is the Excel row number. `status`: `ok` (will be saved),
  `error` (edit `values`, which keep what was written for the wrong fields, and send them to the
  bulk save), `duplicate` (`in_file` with `duplicate_of_row`: it repeats an earlier row of this file;
  `counts.duplicates_by_reason.existing` is always 0 since 2026-12-08), `already_with_koc` (valid and
  not a duplicate, but already saved anywhere: it won't be saved; where is not said; see
  [§21](#21-already-with-koc-upload-check)).
- **Errors:** 400 for an unreadable file, a missing sheet or no Name column; 413 above 5 MB.

### List, stats, export, filter options

`GET /leads`, `GET /leads/stats` and `GET /leads/export` share one filter definition: for the same
parameters the list `total`, the stats `total` and the export's rows are equal. Archived leads are
left out. Admins, view-only and Dhruva logins: all leads; vendor logins: 403.

| Parameter | Meaning |
|---|---|
| `search` | Name, venue, event type, WhatsApp status, response, message sent, follow-up notes, comments, and **any of the lead's phone numbers** by digits (phone-like text with 3 or more digits; `+91 98450 12345` finds `9845012345`); results ranked, the sort is ignored ([section 23](#23-search-in-lead-lists)) |
| `date_from`, `date_to` | **Received** (`created_at`), IST days, inclusive, the rules of the other lists |
| `event_from`, `event_to` | **Any** of the lead's event dates in the range (`YYYY-MM-DD`, inclusive) |
| `upcoming_days` | Any event date from today (IST) to today + N, N from 1 to 366 (not with `event_from` / `event_to`) |
| `venue` | Venue contains, ignoring case |
| `event_type` (repeatable) | Event type contains, ignoring case; repeated values: either |
| `update_status` (repeatable) | The 7 Update values, or `pending` |
| `quote`, `conversion` | Quoted / conversion amount: `has`, `none`, `gt:<amount>`, `lt:<amount>` |
| `follow_up_from`, `follow_up_to`, `follow_up_due=true` | Follow-up date range; due: today or earlier, open leads only |
| `has_phone` | `yes` / `no`: at least one phone number |
| `needs_intervention` | `yes` / `no` |
| `hot` | `yes` / `no` |
| `also_in` | `yes` / `no`: any of the lead's phone numbers also exists in another section (admins and view only) |
| `sort`, `order` | `created_at` (default, `desc`), `updated_at`, `sent_at`, `event_date` (**the earliest event date**), `name`, `venue`, `event_type`, `update_status`, `follow_up_date`, `whatsapp_status`. Empty values last |
| `page`, `page_size` | List only. `page_size` 10, 25, 50 or 100 |

| Method and path | Returns |
|---|---|
| `GET /leads` | `{items (lead objects with sl_no and also_in), total, page, page_size, pages}` |
| `GET /leads/stats` | `{total, kpis, by_status, no_phone, no_event_date, needs_intervention, follow_ups_due, upcoming_30_days (any event date in the next 30 days)}` |
| `GET /leads/export` | `format=xlsx` (default) or `csv`, every matching lead in list order (50,000 at most). File `dhruva_leads_YYYY-MM-DD.<ext>` |
| `POST /leads/{id}/hot`, `DELETE /leads/{id}/hot` | Mark or unmark an active lead (admin, Dhruva) |
| `GET /leads/filter-options` | `{venues, event_types, whatsapp_statuses, updates, has_phone, needs_intervention, sources}`, each `[{value, count}]` |

**Export columns** (the same for admins and Dhruva logins): Sl. No, then the 15 template headings
(Phone numbers as `9845012345, 9845012346`, Event date as `2026-12-04, 2026-12-05`, Needs Dhruva intervention Yes / No, Update as its label),
then Sent at, Added by, Updated by, Updated at (IST), Hot. An export uploads back: every row is
then already present (`already_with_koc`), and the extra columns are ignored.

### Removing the current leads (one time)

`scripts/clear_dhruva_to_koc.py` (preview by default; `--apply --undo-file dhruva_to_koc_undo.sql`)
removes **every** `crm_dhruva_leads` row (archived too) with its `crm_dhruva_event_dates` and
`crm_dhruva_phones`, and the
`crm_lead_activity`, `crm_hot_leads`, `crm_notifications` (+ `crm_notification_reads`) and
`crm_lead_meta` rows with `source = 'dhruva'`. Follow-up reminders are read from the leads, so they go
with them. The preview prints the count grouped by who added the leads (with how many are archived)
and the earliest / latest date added, plus the related rows per table. `--apply` works in one
transaction and writes the undo SQL (INSERTs of every removed row, every column, also
`event_date_text`); run it after the schema SQL.

### Dashboard: `GET /api/v1/analytics/dhruva`

Admins and Dhruva logins (read-only; the same numbers); vendor logins: 403. The period rules of
the other dashboards ([Dashboard](#9-dashboard-date-filter)): `date_from` / `date_to` (IST, at most
366 days, not in the future), `period=all`, the same 400 errors, **but all time when no dates are
sent**. A lead's received date is its `created_at` (IST day). Archived leads aren't counted. Every
number covers the leads received in the period.

| Field | Covers |
|---|---|
| `period` | As in the overview (`all_time`, `granularity` day / week / month, `previous`) |
| `received` | Leads received in the period |
| `previous_period`, `change_pct` | Leads in the same number of days right before, and the % change; `null` for all time (or with 0 before, `change_pct`) |
| `kpis` | [The KPIs](#kpis-the-same-everywhere-adding-up-to-total) plus `pending`, `upcoming_30_days` (events from today to today + 30), date-filtered `hot_count`, and `conversion_amount_count` / `conversion_amount_total` for converted leads with an amount |
| `by_event_type` | `[{value, count}]`; "engagement, wedding" counts for both; values lower-case |
| `top_venues` | Top 10 `[{value, count}]`; spellings that differ only in case or spacing are one venue |
| `events_by_month` | `[{month: "2026-12", count}]` by the earliest event date; `no_event_date`: leads without an event date |
| `inflow` | `[{date, end, total}]` by received date: days, 7-day buckets over 90 days, months for all time |
| `by_status` | `pending` plus the 7 Update values; adds up to `received` |
| `latest` | The 6 newest leads of the period (lead objects) |

## 14. Notifications and hot leads

Notifications are available to admins and linked vendor logins. Dhruva logins receive 403. Vendor
assignment notifications are shared with every login linked to that vendor; each login has its own
read state. Vendor-added KOC notifications are addressed to each admin login, excluding the actor.
Expired notifications and their read records are cleaned up when notification endpoints or
notification creation run; retention is 90 days.

| Method and path | Who | What |
|---|---|---|
| `GET /notifications` | admin, vendor | Newest first, paged with `page`, `page_size`; optional `unread_only=true` and `type=vendor_assigned|vendor_lead_added`. Items include `id`, `type`, `title`, `body`, `created_at` (UTC ISO 8601), `read`, `source`, `lead_key`, `lead_id`, and `lead_ref` for navigation |
| `GET /notifications/unread-count` | admin, vendor | `{unread_count}` for this login (vendor broadcasts are read per login) |
| `POST /notifications/{id}/read` | admin, vendor | Mark one notification read; another recipient's notification is 404 |
| `POST /notifications/read-all` | admin, vendor | Mark all visible notifications read |

Notification types are `vendor_assigned` (an admin assigns or reassigns a lead to a vendor; only
the newly assigned vendor is notified) and `vendor_lead_added` (a vendor adds a lead to KOC). A
bulk KOC upload creates one summary notification per admin only when at least one lead was saved.
No notification is created for a Dhruva lead action. Notification failures are logged and do not
fail the lead action.

Hot flags appear as `is_hot` on every source list item and lead object. `hot=yes|no` is supported
by all four source lists and their stats/exports, and by Vendor → KOC list, stats and export.
Exports include a `Hot` column. For Spin workflow rows the flag lives in the writable
`crm_hot_leads` sidecar; the workflow database remains read-only. Spin, International, Wedding and
Wedding Planner use that sidecar too. Vendor → KOC stores `is_hot`, `hot_marked_by` and
`hot_marked_at` on `crm_vendor_to_koc_leads`.

| Method and path | Who | What |
|---|---|---|
| `POST /leads/{source}/{lead_key}/hot` | admin, visible vendor | Mark a source lead hot; response includes `is_hot`, marker user and timestamp |
| `DELETE /leads/{source}/{lead_key}/hot` | admin, visible vendor | Clear the hot flag |
| `POST /vendor-to-koc/leads/{id}/hot` | admin, owning vendor | Mark a KOC lead hot |
| `DELETE /vendor-to-koc/leads/{id}/hot` | admin, owning vendor | Clear the hot flag |

Admins can toggle any listed lead. Vendor logins can toggle only leads visible to that vendor;
other vendors receive 404. Dhruva logins receive 403. Apply
`migrations/2026-11-19_notifications_hot.sql` to the CRM MySQL database before deploying; do not
apply it to the read-only Spin workflow database. `create_all()` creates the new tables at startup,
but does not add the Vendor → KOC columns to an existing table.

## 15. Activity and follow-up reminders

Activity is recorded for app-created leads, app field edits, real vendor assignment changes,
archive/unarchive and hot on/off actions. Unchanged fields are omitted. Activity writes are
best-effort and a logging failure does not fail the lead action. Vendor users see only fields
visible to them in the section; assignment entries are hidden. Dhruva users can read all activity
for Dhruva leads, including admin-field changes. Sheet sync updates and edits made directly in
Google Sheets are not logged.

| Method and path | Who | What |
|---|---|---|
| `GET /leads/{source}/{lead_key}/activity` | admin, vendor who can see the lead | Newest first; `page` (default 1), `page_size` (default 25, max 100); items include `actor_name`, `actor_role`, `action`, `field`, `old_value`, `new_value`, `created_at` (ISO UTC) |
| `GET /vendor-to-koc/leads/{id}/activity` | admin, owning vendor | Same paging and item shape; vendor sees lead fields and KOC fields shown read-only |
| `GET /dhruva/leads/{id}/activity` | admin, Dhruva | Same paging and item shape; Dhruva activity is read-only |
| `GET /reminders/follow-ups?days=7&sources=wedding,vendor_to_koc` | admin, vendor | Optional comma-separated `sources` subset (`spin`, `whatsapp`, `wedding`, `wedding_planner`, `vendor_to_koc`, `dhruva`, `koc_to_dhruva`; vendors never get `koc_to_dhruva`); items, counts and the days window apply only to requested sources. Vendors remain scoped to their own visible leads. Omit `sources` for the existing default. Bad values: 400 `Unknown source(s): <names>. Allowed: …` |
| `GET /dhruva/reminders/follow-ups?days=7&sources=dhruva,koc_to_dhruva` | admin, view only, Dhruva | Both Dhruva directions: Dhruva → KOC (`source: "dhruva"`) and KOC → Dhruva (`source: "koc_to_dhruva"`); optional `sources` narrows to one (other values: 400). Dhruva logins do not receive the admin-only status field |

Reminder items contain `source`, `lead_key`, `name`, `phone`, `follow_up_date`, and `days_overdue`
(positive overdue, zero today, negative upcoming). Admins also receive `update_status` and, outside
Dhruva, `vendor_name`. Archived, converted and not-interested leads are excluded. Vendors see only
their assigned CRM leads and their own Vendor → KOC leads. The general reminders endpoint returns
403 to Dhruva logins. Spin workflow names and phones are loaded in batches of at most 200 items.

Follow-up dates for Spin, International, Wedding and Wedding planner live in `crm_lead_meta`.
Apply the reviewed migration once to the CRM MySQL database; do not apply it to the read-only Spin
workflow database:

```powershell
mysql --host=<host> --user=<user> --password <database> < migrations/2026-11-19_lead_activity.sql
```

The migration's `ALTER TABLE crm_lead_meta ADD COLUMN follow_up_date` runs only once.
`create_all()` creates `crm_lead_activity` at startup, but does not add columns to an existing table.

---

## 16. View-only role

A view-only login (`crm_users.role = "viewer"`, shown in the UI as **View only**) sees the same data
as an admin and can't change anything. `crm_users.role` is a plain `VARCHAR(20)`, so no migration
is needed.

- **Creating one:** admins only, `POST /api/v1/users` with `role: "viewer"` and no `vendor_id`
  (`vendor_id` → 422). Block / unblock with `PATCH /api/v1/users/{id}` works as for any login.
- **Reads:** the same responses as an admin, admin-only fields included: the 4 sources (lists,
  stats, filter options, `also_in`), lead details, CRM details, activity logs, Vendors → KOC
  (leads, `status_updated_by`, vendors), Dhruva (admin fields, reminders), all three dashboards
  (`?refresh=true` allowed: it only clears the in-memory cache), `/reminders/follow-ups`, GET
  exports and templates, `GET /crm-leads/{source}/fields`, `GET /crm-leads/{source}/{lead_key}`,
  `GET /vendor-to-koc/vendors`, `GET /vendors`, `GET /vendors/stats`, `GET /branches`.
- **Denied reads (403):** `GET /users` (Team), `/sheets/*` (Settings) and `/read/*` (database
  explorer). `GET /users/{id}` works for their own id only (other ids: 404, as for vendor logins).
  `GET /auth/me` returns `role: "viewer"` and `vendor: null`.
- **Writes:** every `POST`, `PUT`, `PATCH` and `DELETE` answers
  `403 {"detail": "View-only logins cannot change data."}`, before the body is validated or the
  lead is looked up. The only exceptions are `POST /auth/login`, `/auth/refresh` and
  `/auth/logout`. The check sits on the whole API router, so new write endpoints are covered
  automatically; a test sends every write operation in the OpenAPI schema as a viewer.
- **Notifications:** `GET /notifications` is always empty (`items: []`, `total: 0`) and
  `GET /notifications/unread-count` is `{"unread_count": 0}`. The expired-notification cleanup
  doesn't run for them.
- **Frontend:** a viewer's `403` with the text above can be shown as a friendly "View only" toast.

### Who can do what

| Action | Admin | View only | Vendor | Dhruva |
|---|---|---|---|---|
| Read the 4 sources, lead details, CRM, activity | all leads | all leads (admin fields) | own leads | 403 |
| Read Vendors → KOC leads and dashboard | all, admin fields | all, admin fields | own, no admin fields | 403 |
| Read Dhruva leads, dashboard and reminders | ✔ admin fields | ✔ admin fields | 403 | ✔ no admin fields |
| `/analytics/overview`, `/reminders/follow-ups` | ✔ | ✔ (same as admin) | own leads | 403 |
| GET exports and templates | ✔ | ✔ | own leads | Dhruva only |
| `GET /crm-leads/{source}/fields`, `/{lead_key}`, `GET /vendors/stats`, `GET /vendor-to-koc/vendors` | ✔ | ✔ | 403 | 403 |
| `GET /users`, `/sheets/*`, `/read/*` | ✔ | 403 | 403 | 403 |
| Notifications | own inbox | always empty | vendor inbox | 403 |
| Add, import, edit, archive leads; CRM details; hot | ✔ | 403 | own leads (CRM details, hot, Vendors → KOC add) | Dhruva leads |
| Vendors, branches, vendor links, sheet sync | ✔ | 403 | 403 | 403 |
| Create users, block / unblock any login | ✔ | 403 | 403 | 403 |
| Login, refresh, logout, `GET /auth/me` | ✔ | ✔ | ✔ | ✔ |

---

## 17. Spin: cut-off, gift leads and history upload

### Cut-off (`SPIN_LIVE_FROM`)

- The setting `SPIN_LIVE_FROM` (`.env`, an India date `YYYY-MM-DD`, default `2026-11-21`) is when
  Spin goes live. Spin shows the workflow rows (listed, as before) **created on or after 00:00 IST
  that day** (`created_at` is UTC: `2026-11-20 18:30:00`), plus **every** CRM spin lead
  (`crm_spin_leads`: added or uploaded, any date). Restart the app after changing it.
- Workflow rows created before the cut-off are hidden from Spin everywhere: list, stats, export,
  filter options, `/analytics/overview`, vendor statistics, reminders, `also_in`, vendor visibility.
  `GET`/`PUT /leads/spin/{key}/crm`, hot and activity on such a key answer `404`, for every role.
  Their CRM rows (`crm_lead_meta`, hot, activity) stay in the database, hidden.
- **KOC → Dhruva is not affected:** it keeps reading every workflow row of any date (section 18).
- Numbers on 2026-11-21 (read-only): 1,667 listed workflow rows before the cut-off (1,523 + 144 gift
  leads), 5 after; 13 hidden leads had CRM data (11 `crm_lead_meta`, 2 hot, 6 activity entries).

### Gift leads (back in Spin)

The separate `wedding_gifts` source is gone (`/wedding-gifts-leads`, `/crm-leads/wedding_gifts/*`,
`/leads/wedding_gifts/*` and `sources=wedding_gifts` answer 404 / 422 / 400). A **gift lead** is a
spin lead whose Other wedding services (`otherWeddingServices`) contains
`Wedding Gifts & Return Gifts` (case-insensitive, also inside a comma-separated combination). It is
listed, counted and exported as Spin. Gift leads **received on or after 2026-11-21 00:00 India time**
(received = the workflow `created_at`, or the upload's Created) **also** go to Kraftyz as an extra
vendor next to their branch / area / manual vendor (`vendor_source: "partner"`, chip "Kraftyz · auto");
Kraftyz never replaces anyone. Since 2026-12-03 this is a **partner rule** admins edit
([section 22](#22-spin-assignment-rules)); the settings `WEDDING_GIFTS_VENDOR_NAME` / `WEDDING_GIFTS_FROM`
apply only while `crm_partner_rules` has no rows. Older gift leads get no automatic Kraftyz (the leads in Kraftyz's own sheet get it from the
migration, [section 19](#19-several-vendors-per-lead)). "Unassigned" leads get nobody, Kraftyz
included; removing Kraftyz from a lead sticks. No such vendor (or inactive): no partner.

Kraftyz's logins see and update their own copy of those leads. Migration: `migrations/2026-11-21_wedding_gifts_back_to_spin.sql` moves any CRM
row still under `wedding_gifts` back to `spin` (preview, conflict checks, rollback); on 2026-11-21
there were none (the old migration was never applied, and it was deleted).

### History upload (`POST /crm-leads/spin/import`)

- **Duplicate check:** workflow rows created before the cut-off are ignored, so the history can be
  uploaded. Rows on or after it (listed or not) are still `existing_workflow` duplicates, and every
  CRM spin lead (archived too) is still `existing_added`. Other sources' uploads no longer report
  `other_source: spin` for hidden rows.
- **Assigned to:** a vendor name → that vendor (manual); several, comma-separated (`RJ, Kraftyz`)
  → each of them; `Automatic` → the branch / area rules (plus the partner rules, e.g. Kraftyz for gift
  leads, [section 22](#22-spin-assignment-rules)); empty or `Unassigned` → unassigned.
- **Columns:** the template and the export gain **Other wedding services** and **Quantity
  required** (after Budget); both are stored with the lead (`additional_details`), so an exported
  file uploads back. Budget is the estimated budget per card (`Estimated budget per card` is
  accepted as its header). `Created` keeps the history date (empty = now).
- Uploaded leads are never in KOC → Dhruva.

### Other wedding services in the list

- `GET /spin-leads` items already carry `additional_details.otherWeddingServices` (the column).
- Filter `other_services` (text, contains, any case; max 200), on `GET /spin-leads`, `/stats` and
  `/crm-leads/spin/export` alike, e.g. `?other_services=Wedding%20Gifts%20%26%20Return%20Gifts`.
- `GET /spin-leads/filter-options` adds `other_services`: `[{value, count}]`, each individual
  service (values split on commas) with its number of leads, most common first. The options are the
  values actually present in the data (workflow rows and CRM spin leads), never a fixed list.
- Vendor logins see, filter and search only the services their own rules match
  ([section 26](#26-vendor-logins-only-their-own-other-wedding-services)).

### Filling from Spin game

Uploaded Spin leads get their **empty** fields from the workflow `spin_lead` row ("Spin game") with
the same phone (last 10 digits, any date: usually the hidden history row). The workflow database is
only read.
- **Which row:** rows whose filled name, event date, occasion type or branch conflict with the
  upload's filled values are dropped; of the rest, the one created closest to the upload's created
  date. Skipped (and reported) when none is left, when two are equally close, or when several are
  left and the upload had no created date (empty = upload time says nothing).
- **What:** only fields empty in the upload, mapped as the export maps them: name, email, lead
  occasion, branch (`branch_id`; an id the CRM doesn't know stays empty) and every Spin template field
  stored in `additional_details` (pincode, occasion type, event date, budget, other wedding services,
  quantity required, bride/groom details, venue, service fields …). A filled field is never
  overwritten; the created date and the CRM columns (assignment, update, amounts, notes,
  follow-up) are never touched.
- **Bulk import** (`POST /crm-leads/spin/import`): new rows are filled when saved; the preview shows
  `fill` / `fill_skipped` per row. Each filled lead gets a `filled_from_workflow` activity entry
  (field: the filled fields; new value: `workflow lead <id>`).
- **Leads uploaded before this:** `scripts/fill_spin_from_workflow.py`. Default: read-only preview
  (per lead: id, name, phone, matched workflow id and the fields it would fill, or why skipped).
  `--apply --undo-file <path>`: one transaction, a `filled_from_workflow` entry per lead, the undo SQL
  (restores name, email, occasion, `branch_id` and `additional_details`; deletes those activity
  entries), then commit; any error rolls everything back.

```
venv\Scripts\python scripts\fill_spin_from_workflow.py
venv\Scripts\python scripts\fill_spin_from_workflow.py --apply --undo-file fill_spin_undo.sql
```

### Re-key the hidden leads' CRM data (after the history upload)

`scripts/rekey_spin_history.py` matches each hidden workflow lead that has CRM data
(`crm_lead_meta`, `crm_hot_leads`, `crm_lead_activity`, plus `crm_notifications` links) to its
uploaded copy in `crm_spin_leads` by phone (last 10 digits) and moves the rows to the new `crm-<id>`
key.

```
venv\Scripts\python scripts\rekey_spin_history.py                                  # preview (read-only)
venv\Scripts\python scripts\rekey_spin_history.py --apply --undo-file rekey_undo.sql
```

- **Preview (default):** read-only. Lists each match (old key → new key, phone's last 4 digits) with
  what would move and merge, and the leads skipped: no uploaded copy, 2+ copies with the phone, a
  copy claimed by 2+ hidden leads, not in the workflow database. Live leads are never touched.
- **Merge:** when the upload already created CRM details for the new key, a field the upload filled
  is never overwritten ("keep upload … (old …)"); an empty one is filled from the old row
  ("merge …"). Assigned to counts as filled when the upload named a vendor or said Unassigned.
  A hot flag moves unless the new lead is already hot; activity and notifications always move.
- **Apply:** one MySQL transaction; it re-plans, checks nothing changed since, moves the rows,
  writes the undo SQL (`--undo-file`, required, must not exist) and commits. Any error or conflict
  rolls everything back. To undo later, run the undo file in MySQL.

---

## 18. KOC → Dhruva

A section of the Dhruva flow, source key `koc_to_dhruva` (label **KOC → Dhruva**): the spin leads
KOC shares with Dhruva by rule. Dhruva works these leads (the receiver edits), as admins work the
Dhruva → KOC leads.

- **Rule:** every workflow `spin_lead` row (listed as Spin or not: `otherWeddingServices` doesn't
  matter) **created on or after `SPIN_LIVE_FROM`** (the Spin cut-off; older rows are hidden here
  everywhere: list, stats, export, details, dashboard, reminders, `also_in`) where
  `estimatedBudgetPerCard` is **≥ 70**, **or else** `quantityRequired` is **≥ 1000** (also when the
  budget is empty or below 70). Both use the value's **starting number** (commas removed first),
  whatever the range separator (`-`, `–`, `_`, `to`): `70-100` / `70_100` / `70 to 100` → 70 (yes),
  `40-70` → 40 (no), `2000+` / `500_PLUS` → 2000 / 500, `1000-2000` → 1000 (yes), `500-1000` → 500
  (no), `1,000-2,000` → 1000. Values starting with **under, below, less than or `<`** (any case:
  `UNDER_70`, `below 70`, `<1000`) **never qualify**; empty / N/A / no number = no value. The Python
  check (`spin_leads.rule_number`) and the PostgreSQL filter (`_rule_number_expr`: `~*` and
  `substring … FROM` with the same patterns) agree.
  Which rule matched is not returned; the `reason` filter (`budget`: the budget rule; `quantity`:
  only the quantity rule) still narrows lists, stats and exports.
- **Uploaded rows:** the history before the cut-off is uploaded by admins (see Upload below) into
  `crm_koc_dhruva_leads` (keys `kd-<id>`). **Every uploaded row is listed**; the budget / quantity
  rule is never a filter. They count everywhere the workflow rows do
  (list, stats, export, details, dashboard, reminders, `also_in`), and the CRM details, hot star and
  activity work on them exactly as on workflow rows, for admins and Dhruva logins.
- **CRM spin leads are never included** (added or uploaded to Spin, whatever their budget or quantity).
  The other way round, a KOC → Dhruva lead **never creates a Spin lead** and never runs vendor
  rules (see [Upload and Spin](#upload-and-spin)).
- **In both places:** leads on or after the spin cut-off are in Spin too. This section keeps its own
  CRM details (`crm_lead_meta` with `source = "koc_to_dhruva"`), hot flags and activity, so a Dhruva
  Update or quote never changes the Spin record, and the other way round. Lead keys are the same
  (`spin_lead` id).
- **Never assigned:** no vendor, no automatic rules (`crm.vendor` is always `null`).
- **No single add**, and no edit or archive of an uploaded row's basic fields yet.

### Who

| | Admin | View only | Dhruva login | Vendor |
|---|---|---|---|---|
| List, stats, filter options, export, lead, activity, dashboard | ✔ | ✔ | ✔ | 403 |
| `PUT …/crm`, hot | ✔ | 403 (view only) | ✔ | 403 |
| `also_in` entry "KOC → Dhruva" on other sections' leads | ✔ | ✔ | — | never |

### Endpoints (prefix `/api/v1/koc-to-dhruva`)

| Need | Endpoint |
|---|---|
| List, stats, filter options | `GET /leads`, `/leads/stats`, `/leads/filter-options`. The list and the export take `sort` (a column, `additional_details.<key>`, or `received`) and `order`; no `sort` = newest first ([list order](#24-default-order-of-the-lists-newest-first)) |
| Export (exactly the list) | `GET /leads/export?format=xlsx\|csv` |
| One lead | `GET /leads/{lead_key}` (404 when the lead doesn't match the rule) |
| CRM details | `GET`/`PUT /leads/{lead_key}/crm` |
| Hot, activity | `POST`/`DELETE /leads/{lead_key}/hot`, `GET /leads/{lead_key}/activity` |
| Upload (admins) | `GET /leads/template?format=xlsx\|csv`, `POST /leads/import/preview` (file), `POST /leads/import` (rows) |

### Upload (admins only; view-only, Dhruva and vendor logins: 403)

Preview → fix → submit, like the KOC → Vendors uploads.
- **Template:** the export's columns without Sl. No: Name, **Phone** (required), Email, Occasion,
  Event date, Branch, Branch code (read-only), Estimated budget per card, Quantity required, Received
  (empty: the workflow row's received date, else now), Update, Additional comments, Quoted amount, Quoted date (read-only), Conversion
  amount, Follow-up date, Hot (read-only), then **Source** and **Relation** (optional, template only,
  not in the export). Optional extra columns: Pincode, Other wedding services. An export uploads back
  (its rows show as duplicates).
- **Source** (≤ 50 characters, e.g. Instagram) → the lead's `source`; empty or N/A → `crm` (as before).
  **Relation** (≤ 100, e.g. Sister) → the lead's `occasion` column. Header aliases:
  `Lead source`, `Lead occasion`. Neither is ever required; both count in the duplicate check like
  any field (a different Source or Relation = another lead), except that `crm` (no Source given)
  never conflicts.
- **Header names** (any case, spaces and punctuation ignored): the template's, the field keys and
  `additional_details.<key>` (as in the workflow), and the export names of KOC → Dhruva and Spin.
  Name: `Lead`, `Lead name`, `Customer name`. Phone: `Contact`, `Mobile`, `Mobile number`,
  `Phone number`, `WhatsApp number`. Email: `Email address`, `Email ID`, `Mail`. Occasion:
  `occasionType`, `Event type`, `Type of occasion`. Event date: `occasionDate`, `Wedding date`,
  `Date of event`. Branch: `Store`, `Branch name`, `Store name`, `Branch ID`. Estimated budget per
  card: `Budget`, `Budget per card`, `Estimated budget`, `Price per card`. Quantity required:
  `Quantity`, `Qty`, `No of cards`, `Number of cards`, `Cards`. Received: `Created`, `Created at`,
  `Timestamp`, `Received at`, `Received on`, `Date received`, `Submitted`, `Submitted at`. Pincode:
  `Pin`, `Zip code`, `Postal code`. Other wedding services: `Other services`, `Wedding services`,
  `Services`. Source: `Lead source`, `UTM source`. Relation: `Lead occasion`, `Relationship`,
  `Relation to couple`. A column with any other name is listed in `ignored_columns`.
- **Budgets Excel turned into dates:** Excel stores `1-10` as 1 October and `10-20` as October 2020.
  A date cell (or its text, `01 Oct 2026`) in the budget column is read back as the range: the 1st
  of a month in another year than the current one is month-year (`01 Oct 2020` → `10-20`); any other
  date is day and month, lower first (`01 Oct 2026` → `1-10`). Format the column as Text in Excel to
  avoid it.
- **Filled from the workflow:** every field the row leaves empty is filled from the workflow row
  (any date, before the cut-off too) with the same **last 10 phone digits**, and **stored** in the
  row: Name, Email, Occasion, Event date, Branch, Estimated budget per card, Quantity required,
  Pincode, Other wedding services, Relation (the workflow's Lead occasion). A value in the file is
  never overwritten. When several workflow rows have the phone, the one whose name, event date,
  occasion and branch don't conflict with the row is used; if still several, the one created closest
  to the row's Received (none given: not filled, `fill_skipped` says why). **Received** = the file's
  Received (or Timestamp / Created) column, else the workflow row's `created_at`, else the upload
  time. Each row's preview and save result has `fill`: `{workflow_id, fields: {…}, received}` (or
  `fill_skipped`); the duplicate check compares the filled values. Activity: `filled_from_workflow`.
- **Backfill of rows uploaded before this** (one time):
  `scripts/backfill_koc_dhruva_fields.py` (preview by default; `--apply --undo-file <path>`) fills
  and stores the empty fields of every `crm_koc_dhruva_leads` row the same way. A Received that is
  only the upload time (within 2 minutes of the row's `created` activity entry) becomes the workflow
  row's `created_at`, and budgets Excel turned into dates are read back as above. The preview prints,
  per field, how many rows get it, the rows with no workflow row for the phone, and the rows with no
  single matching workflow row. `--apply` re-plans in one transaction, writes the undo SQL (restores
  the previous values and removes the activity entries) and commits; restart the app afterwards.
- **`POST /leads/import/preview`** (`multipart/form-data`: `file`, `sheet_name`): the same answer as
  `POST /crm-leads/{source}/import/preview` (`columns`, `ignored_columns`, `read_only_columns`,
  `rows` with `status` / `values` / `errors` / `duplicate`, `counts`). Saves nothing.
- **`POST /leads/import`** (`{rows: [{row, values}]}`, ≤ 5,000): checks every row again and saves the
  passing ones; Update, Additional comments, Quoted amount, Conversion amount and Follow-up date go to
  the section's CRM details (never a vendor). Answer as `POST /crm-leads/{source}/import`.
- **Duplicates** ([same phone, no conflicting field](#4-duplicates)): an uploaded row (archived too), a live
  workflow row of the section, or an earlier row of the file. Workflow rows before the cut-off are
  ignored, so the history can be uploaded even when the workflow still has it.
- **Migration:** `migrations/2026-11-22_koc_dhruva_uploads.sql` creates the table.

#### Upload and Spin

A KOC → Dhruva lead is **only a KOC → Dhruva lead**: an upload (and there is no single add) never
creates a Spin lead, never runs vendor rules, and never changes a Spin lead or its vendors. Every
row is matched with the **Spin leads** (as the Spin list: uploaded Spin leads not archived, and
workflow rows in Spin, i.e. listed and on or after the cut-off) by the **last 10 digits of the
phone**, only to show the link. Preview and save both add to each row:

| `spin.action` | Meaning |
|---|---|
| `matched` | `spin.leads`: `[{lead_key, origin, name, vendors: [{id, name}]}]`, each matching Spin lead with its vendors now. Nothing in Spin changes (vendors, per-vendor copies, Update, hot). |
| `not_in_spin` | No Spin lead with this phone (or no usable phone). Only the KOC → Dhruva row is saved, for Dhruva. |

Each row also has `also_in`: `[{"source": "spin", "count", "vendors": [names]}]` when matched, `[]`
otherwise. `counts` adds `spin_matched` and `spin_not_in_spin` (every row, saved or not). The KOC →
Dhruva duplicate rule is unchanged; there is no Spin duplicate check. After the save, the usual
`also_in` shows the link both ways (a Spin lead shows `koc_to_dhruva` to admins and view-only
logins; a KOC → Dhruva lead shows `spin`).

**Cleanup** (one time): for a while an upload also created an uploaded Spin lead for each row not
in Spin. `scripts/remove_koc_created_spin_leads.py` removes them (preview by default; `--apply
--undo-file <path>`). It finds them by the activity entry that upload wrote on each one
(`crm_lead_activity`: `source = 'spin'`, `action = 'created'`, `new_value = 'from KOC → Dhruva
kd-<id>'`; a normal Spin upload writes `created`). Each is removed with its vendor assignments,
per-vendor copies, hot stars, activity and notifications; the KOC → Dhruva rows stay. A lead
someone already worked on (any copy with an Update other than pending, notes, a quote, a conversion
amount or a follow-up date; a hot star; or any other activity entry) is **skipped and listed**.
Imported Spin leads without the entry that look like a copy of a KOC → Dhruva row (same phone and
name, same login, within 2 minutes) are only listed. The preview prints the count, the `crm-<id>`
range, each lead's key, phone, vendors and KOC → Dhruva row, and the skipped ones with why. The undo
file re-inserts every removed row.

**Empty and N/A values** (`N/A`, `NA`, `-`, `nil` … read as empty): the field is saved empty. An empty budget or quantity still uploads; the row is listed in KOC → Dhruva (the 70 / 1000
rule never filters uploaded rows) and in the dashboard's `not_given` budget band, unless the
workflow row of the phone has a value (filled, see above). In the duplicate checks an empty field never conflicts
(a row with an empty budget is a duplicate of a lead with the same other fields and any budget).

- **List items** (list, details, export): the Spin list's fields, including the branch exactly as
  Spin gives it (`branch_id`, and `branch`: `{id, name, code, city}` from the Branches page;
  `{id, name: "Branch <id>", code: null, city: null}` for an unknown id; `null` without a branch id,
  no pincode-area fallback), plus `lead_key`, `occasion`,
  `event_date`, `pincode`, `estimated_budget_per_card`, `quantity_required`, `received`, the section's
  `crm` (`update_status`, `notes` = additional comments, `quoted_amount`, `quoted_date`,
  `conversion_amount`, `follow_up_date`), `is_hot` and `also_in`.
- **Filters** (list, stats and export alike): the shared ones (`search`, `date_from`/`date_to` or
  `period` = received, `event_from`/`event_to`/`upcoming_days`, `update_status`, `quote`, `conversion`,
  `follow_up`, `hot`, `also_in`, `origin`), plus `branch`, `pincode`, `budget` (exact), `occasion`
  (contains), `quantity_min` / `quantity_max`, `reason` (`budget` \| `quantity`); `sort` / `order`
  (empty values last);
  `page_size` 10, 25, 50 or 100. `vendor_id` and `unassigned` answer 400 (never assigned).
- **Stats:** `{total, kpis}`; `total` equals the list's total for the same filters.
- **Filter options:** budgets, pincodes, branches, origins and updates (as Spin), plus `occasions`
  and `quantity_range`.
- **Export columns:** Sl. No, Name, Phone, Email, Occasion, Event date, Branch, Branch code, Estimated
  budget per card, Quantity required, Received, Update, Additional comments, Quoted amount, Quoted
  date, Conversion amount, Follow-up date, Hot. Branch and Branch code are resolved as in the Spin
  export: the Branches page, then the 12 built-in stores; Branch code is code and city
  (`JNG-004 · Bangalore`); empty for an unknown or missing branch id. No Reason or Pincode column
  (the `reason` and `pincode` filters still apply).
- **`PUT …/crm` body** (send only what changes; `null` clears): `update_status` (the same 7 values),
  `notes`, `quoted_amount`, `quoted_date`, `conversion_amount`, `follow_up_date`. Any other field
  (e.g. `vendor_id`): 422. Each change is logged in the activity.

### Dashboard: `GET /api/v1/analytics/koc-to-dhruva`

No potential value anywhere (removed from the list, details, sort and dashboard: no
`kpis.potential_value`, no `top_value_leads`).

A separate endpoint (not a parameter on `/analytics/dhruva`: the breakdowns differ). The shared
period rules (`date_from` / `date_to`, `period=all`), **all time by default**; received =
`created_at` (IST day). Admins, view-only and Dhruva logins; vendors 403.

- **Open lead:** Update pending, interested or will call back. Closed: converted, purchased with us,
  not converted, not interested, purchased elsewhere.
- **Period:** every number covers the leads received in the period, except `follow_ups_due`.
- **List entries** (`upcoming_events.next`, `stale.oldest`): `lead_key`, `name`, `phone`, `phones`,
  `email`, `event_date`, `budget`, `quantity`, `update_status` (`null` = pending),
  `status_label`; `stale.oldest` adds `received` and `last_update` (last CRM change, `null` if never).
- **Contact details** (every list entry, `latest` too): `phones` = every number in the lead's phone
  field, as written (a field can hold several, separated by `,` `;` `/` or line breaks; repeats and
  N/A-like values dropped, order kept; `[]` when none); `phone` = the first of them (`null` when none);
  `email` as stored (`null` when empty). Shown to the same logins that see them in the KOC → Dhruva
  lead list (admins, view-only, Dhruva); vendor logins get 403 here as before, so no contact details.

| Field | Covers |
|---|---|
| `received`, `previous_period`, `change_pct` | Leads received in the period, and the comparison |
| `kpis` | `shared` (leads received), `pending` (no Update), `interested`, `quotes_count` / `quoted_count` and `quoted_total`, `converted` and `converted_pct` (of shared), `conversion_total`, `conversion_amount_count` / `conversion_amount_total` (AOV inputs: converted leads with an amount), `follow_ups_due` (**every** open lead with a follow-up date today or earlier, not limited to the period), plus `total`, `not_interested`, `conversion_count`, `hot_count` |
| `funnel` | `[{stage, count}]`: `shared` → `contacted` (any Update or quote) → `interested` (interested, will call back, quoted, converted or purchased with us) → `quoted` (quoted amount or date, or converted) → `converted`. Each lead counts at every stage up to the furthest it reached |
| `upcoming_events` | Open leads with an event date (`YYYY-MM-DD`) from today: `next_30_days`, `next_60_days`, `next_90_days` (counts, today included), `next` (the 10 soonest, any date from today) |
| `monthly` | `[{month: "YYYY-MM", shared, converted}]` for every month of the period, by the month the lead was received (`converted` = those leads converted now) |
| `by_branch` | `[{branch_id, name, code, leads, converted, conversion_amount}]`: branch resolved as the export (Branches page, then the built-in stores; `code` = `CHA-001 · Bangalore`); leads without a known branch in one row with `branch_id`, `name` and `code` `null`. Most leads first |
| `by_budget_band` | `[{band, leads, converted, converted_pct}]` for `70-100`, `100-200`, `200-500`, `500+`, `under_70`, `not_given` (`converted_pct` `null` when no leads) |
| `stale` | `{count, oldest}`: open leads whose last CRM change (or arrival, if never changed) is 7+ days before today; `oldest` = the 10 longest untouched |
| `latest` | The 6 newest leads: `lead_key`, `name`, `phone`, `phones`, `email`, `occasion`, `event_date`, `budget`, `quantity`, `update_status`, `status_label`, `received` |
| `by_occasion`, `inflow`, `by_status`, `top_cities` | Kept for the current screen: top 10 occasions; `[{date, end, total}]` per day / week / month; `pending` plus every Update; city or pincode area |

No field carries the lead's reason (the `reason` list filter still works).

### Reminders and also_in

- Follow-ups set here appear in `GET /dhruva/reminders/follow-ups` (both Dhruva directions, each item
  with its `source`; `sources=koc_to_dhruva` or `sources=dhruva` narrows it) and, for admins and
  view-only logins, in `GET /reminders/follow-ups` (`sources` accepts `koc_to_dhruva`).
- `also_in`: a lead whose phone belongs to a KOC → Dhruva lead (any date) shows
  `{"source": "koc_to_dhruva", …}` to admins and view-only logins (vendors never). A KOC → Dhruva
  lead shows `spin` only for leads in the Spin list (live workflow rows, CRM spin leads); Dhruva
  logins see no other section here (empty `also_in`).

---

## 19. Several vendors per lead

A lead in **spin, whatsapp, wedding or wedding_planner** can have several vendors. Each vendor works
**its own copy** of the CRM details: Update, quoted amount and date, conversion amount, follow-up,
notes, hot star and activity entries. KOC → Dhruva is unchanged (one row, never a vendor).

### Who has a lead

1. **Unassigned** (`auto_assign: false`): nobody, not even Kraftyz.
2. **Main vendor(s):** the manual vendors if the lead has any (they replace the automatic one);
   otherwise the automatic one (sheet → branch → area rules). **Spin only, the service rule:** the
   automatic vendor is kept only when the lead's services (its main service and its Other wedding
   services, [section 22](#main-service)) name one of that vendor's keywords (see below); otherwise the lead gets **no** automatic vendor (it does not fall through to
   the next rule or to the fallback vendor).
3. **Plus partner rules (spin):** every active vendor whose rule's keyword is in the lead's services
   (main service or Other wedding services) and whose dates contain the lead's received date, e.g. Kraftyz for gift leads
   ([section 22](#22-spin-assignment-rules)). Added, never replacing.
4. **Minus removed vendors:** a vendor an admin removed never comes back from a rule.

Only active vendors are chosen by rules or can be added. A manual vendor later deactivated keeps
the lead (and its name).

#### Spin service rule

Which spin leads a vendor gets **automatically** (by branch or area rules), by the lead's
`otherWeddingServices` and, since 2026-12-17, its main service (`service`, [section 22](#main-service)). Since 2026-12-03 admins edit these **service conditions**
([section 22](#22-spin-assignment-rules)); seeded with:

| Vendor | Gets a spin lead automatically when Other wedding services names |
|---|---|
| Phodeo | Photography and/or Videography |
| OHP | Photography and/or Videography |
| RJ | Photography and/or Videography, or "Not Interested" |

- Matching: case-insensitive, whole words, against each comma-separated service: `photography`
  matches `Photography & Videography`; `not interested` matches `Not Interested`. Other services
  (gifts, decor, makeup…) alone don't match. A lead with several services matches if any one does.
- Stored in `crm_vendor_service_conditions` (one row per vendor). A vendor without a condition has
  none (e.g. Kraftyz); an empty list means it never gets spin leads automatically. The `.env` setting
  `SPIN_VENDOR_SERVICES` (JSON, vendor names any case) is only the fallback while that table has no rows.
- Not affected: manual vendors (`vendor_id` / `vendor_ids`, uploads naming a vendor), removed vendors,
  Unassigned, the partner rules (e.g. Kraftyz), and the other sources (whatsapp, wedding, wedding planner).
- Computed when read (nothing is stored), so it applies to every spin lead at once, old and new: the
  list, vendor visibility, `GET /leads/spin/{key}/crm`, stats, `/vendors/stats` and exports agree. A
  vendor's copy of the CRM details stays in `crm_lead_meta` if a lead stops being assigned to it, and
  comes back if the vendor is assigned again.
- When introduced (2026-11-30, live data): 237 of the 294 automatic RJ / Phodeo / OHP spin
  assignments were dropped (Phodeo 125, OHP 107, RJ 5), mostly "Not Interested" leads; 1 of them had an Update.

### The `crm` object

Every list item's `crm` (and `GET` / `PUT /leads/{source}/{key}/crm`) for **admins and view-only
logins**:

```json
{
  "lead_key": "404",
  "vendor": {"id": 2, "name": "Phodeo"},          // the first vendor (null: none)
  "vendor_source": "suggested",                   // manual | sheet | branch | suggested | partner
  "vendors": [
    {"vendor": {"id": 2, "name": "Phodeo"}, "vendor_source": "suggested", "update_status": "not_interested",
     "quoted_amount": 1000, "quoted_date": null, "conversion_amount": null, "follow_up_date": null,
     "notes": "…", "updated_at": "…", "updated_by_name": "phodeo", "is_hot": false},
    {"vendor": {"id": 4, "name": "Kraftyz"}, "vendor_source": "partner", "update_status": "interested", …}
  ],
  "update_status": "interested",        // overall: the best Update of all copies
  "quoted_amount": 1500,                // overall: summed
  "conversion_amount": null,            // overall: summed
  "quoted_date": null,                  // overall: the latest
  "follow_up_date": null,               // overall: the earliest
  "notes": "…", "updated_at": "…", "updated_by_name": "…",
  "is_hot": false,                      // hot on any copy
  "suggested_vendor": {…},              // a hint, never an assignment (see below)
  "unassigned_reason": null,            // spin only: why it has no vendor (see below)
  "auto_assign": true
}
```

**"Assigned to"** = `vendors` (one chip per entry; `[]` = nobody); `vendor` / `vendor_source` are only
the first entry. **`suggested_vendor`** is what the area rules alone would pick: a hint, never shown
as an assignment and never used when `vendors` is empty. Spin: `null` when that vendor's service
condition rejects the lead (so a gifts-only lead isn't "suggested" to a photography-only vendor).
`GET /leads/{source}/{key}/crm` gives it only for a lead without vendors (the list gives it always).

#### Why a spin lead has no vendor (`unassigned_reason`)

**Spin only** (other sources don't have the key). `null` when the lead has vendors, when it is
**Unassigned** (`auto_assign: false`), and for vendor logins. Otherwise (Automatic mode, `vendors: []`):

```json
"unassigned_reason": {"code": "service_not_taken", "vendor": {"id": 3, "name": "OHP"}}
```

| `code` | `vendor` | Meaning |
|---|---|---|
| `vendor_removed` | the removed vendor | An admin removed the vendor a rule gives it (`DELETE …/vendors/{id}`): the branch / area vendor (when its service condition takes the lead), else a partner. |
| `vendor_paused` | the branch / area vendor | That vendor's service condition is empty: **Pause automatic Spin leads** in Lead rules → Services it takes ("Paused — takes no Spin leads automatically"). |
| `service_not_taken` | the branch / area vendor | That vendor's service condition doesn't name any of the lead's services (main service or Other wedding services). |
| `vendor_inactive` | the branch vendor | The branch vendor (dated rule, else the Branches page vendor) is inactive and the area rules found nobody else. |
| `no_branch_vendor` | `null` | No branch vendor and no area rule matches (in practice: no branch and no location, since the fallback vendor takes every lead with a location). |

Checked in this order (the first that applies). The branch / area vendor is the one the rules pick
([section 22](#22-spin-assignment-rules)): branch vendor rule for the received date, else the Branches page
vendor, else (inactive or none) the area rules. An inactive branch vendor whose area-rule replacement
rejects the lead's services gives `service_not_taken` with the replacement. Computed when read, like
the assignment: the list and `GET /leads/spin/{key}/crm` agree.

Best Update: converted > purchased with us > interested > will call back > not converted >
purchased elsewhere > not interested > pending.

**Vendor logins** get only their own copy: the same shape with `vendors` = their one entry and the
top-level values = that copy's (`is_hot` / `follow_up_date` on the item too). They never see other
vendors' copies, names or numbers.

### Editing

| What | Endpoint | Who |
|---|---|---|
| Update, amounts, quoted date, follow-up, notes | `PUT /leads/{source}/{key}/crm` (`?vendor=<id>` for admins) | vendor: its own copy; admin: the copy in `?vendor=` |
| Hot star | `POST` / `DELETE /leads/{source}/{key}/hot` (`?vendor=<id>` for admins) | same |
| Add a vendor | `POST /leads/{source}/{key}/vendors/{vendor_id}` | admin |
| Remove a vendor | `DELETE /leads/{source}/{key}/vendors/{vendor_id}` | admin |
| Set all manual vendors | `PUT …/crm` with `{"vendor_ids": [2, 4]}` (`[]` = back to automatic) | admin |
| One manual vendor (as before) | `PUT …/crm` with `{"vendor_id": 2}` (`null` = automatic) | admin |
| Unassigned / automatic | `PUT …/crm` with `{"assigned_to": "unassigned"}` or `"automatic"` | admin |

- **`?vendor=`** (admins): one of the lead's vendors, or `0` for the lead's own (vendor-less) row.
  Without it: the lead's only vendor, or the own row when it has none; a lead with **several
  vendors answers 422** (`This lead has several vendors: choose whose copy with ?vendor=…`). A vendor
  that doesn't have the lead: 422. Vendor logins never send it (their own copy is used).
- **Add** (`POST …/vendors/{id}`): the vendor must be active (unknown 404, inactive 422). The current
  main vendors keep the lead (they become manual, since a manual vendor replaces the automatic one);
  partner rules still apply. Adding a vendor to an **Unassigned** lead ends Unassigned. The new
  vendor gets a `vendor_assigned` notification; activity: `assigned`, field `vendors`. Returns the
  `crm` object.
- **Remove** (`DELETE …/vendors/{id}`): 404 when that vendor doesn't have the lead. It sticks: no rule
  gives the lead back to it. Its copy is kept (and shows again if the vendor is added back).
  Activity: `unassigned`, field `vendors`.
- `vendor_id`, `vendor_ids` and `assigned_to` are exclusive (422 if more than one is sent). Vendor
  logins sending any of them: 403.

### Everywhere else

- **Visibility:** a vendor sees a lead when it is one of the lead's vendors (lists, details, `also_in`,
  reminders, notifications, `/auth/me` `sources`).
- **Filters:** "Assigned to" (`vendor_id`, repeatable) matches **any** of the lead's vendors;
  `unassigned=true` = no vendor. Update / quote / conversion / hot / follow-up filters: admins the
  overall values, vendors their own copy.
- **Stats, KPIs, dashboard:** overall numbers count each lead **once** with its overall values
  (converted if any vendor converted; amounts summed across vendors). Vendor logins: their own copy
  only. Vendor statistics and `lead_count` count a lead for each of its vendors.
- **Reminders** (`/reminders/follow-ups`): one per copy with a follow-up; each item has `vendor_id`
  (whose copy; `null` = the lead's own row). Vendors get only their own copy's.
- **Activity** (`/leads/{source}/{key}/activity`): each entry has `vendor_id` (the copy it concerns;
  `null` = the lead itself). Vendors see their own copy's entries and the lead's.
- **Export:** admins: **Assigned to** lists every vendor (`Phodeo · auto, Kraftyz · auto`), the new
  **Vendor updates** column has each vendor's copy (`Phodeo: Not interested; Kraftyz: Interested,
  quoted ₹500`), and Update / amounts are the overall values. Vendor logins: no Assigned to or Vendor
  updates column; Update / amounts are their own copy's. Vendor updates is read-only on upload
  (ignored), like Quoted date; the template has it too.
- **Upload "Assigned to":** several vendors comma-separated (`RJ, Kraftyz`) → each becomes a manual
  vendor; the row's Update / Quoted amount / Conversion amount go to the **first** vendor's copy.
  `Automatic` (or only `· auto` names) → the rules; the CRM values go to the main automatic vendor's
  copy. Empty / `Unassigned` → unassigned (the values stay on the lead's own row).

### Database and migration (one time)

Schema: `migrations/2026-11-23_lead_vendors.sql` (MySQL): `crm_lead_meta.copy_vendor_id` (0 = the
lead's own row; unique per source, key, copy), `crm_hot_leads.vendor_id` (0 = own row),
`crm_lead_activity.vendor_id` (NULL = the lead), and the new `crm_lead_assignments` (manual choices:
`added` / `removed`). The app must not run the new code before this SQL.

Data: `scripts/migrate_lead_vendors.py` (preview by default):

1. Each existing `crm_lead_meta` row (and hot star) of the four sources becomes the copy of the lead's
   **current vendor** (its manual vendor, which also becomes an `added` assignment; else its main
   automatic vendor). Leads without a vendor, or Unassigned, keep the own row (admin data).
2. With `--sheet <path>` (Kraftyz's sheet: Relation, Timestamp, Name, Phone, Branch, occasion_date,
   occasion, Updates, Additional comments): Spin leads (workflow and uploaded) are matched by the last
   10 digits of the phone; the `Testing` / 9999999990 row is skipped; leads already Kraftyz's are
   skipped; Kraftyz is **added** (the current vendors keep the lead) and its copy is filled:

   | Sheet Updates | Kraftyz's Update |
   |---|---|
   | Already booked someone else | purchased elsewhere |
   | Not interested | not interested |
   | Will get back · Didnt pickup call · Non reachable | will call back |
   | Catalogue to be shared · Catalogue shared | interested |
   | empty | pending |
   | anything else | pending; the notes get `Original update: …` |

   Additional comments → Kraftyz's notes. Any case and spacing; apostrophes ignored.

The preview prints the copies moved per vendor, rows kept, conflicts, and for Kraftyz: leads gaining
it per current vendor, already Kraftyz's, unmatched phones, phones matching several leads (all get
Kraftyz), skipped test rows and unknown Update texts. `--apply --undo-file <path>` re-plans inside one
transaction, applies, writes the undo SQL (the file must not exist) and commits; any error rolls
everything back. The workflow database is only read. **Never commit the sheet** (gitignored).

```
venv\Scripts\python scripts\migrate_lead_vendors.py --sheet C:\vendorcrm\CRM-backend\kraftyz_leads.xlsx
venv\Scripts\python scripts\migrate_lead_vendors.py --sheet C:\vendorcrm\CRM-backend\kraftyz_leads.xlsx --apply --undo-file lead_vendors_undo.sql
```

`scripts/rekey_spin_history.py` (section 17) only handles the one-row-per-lead data from before this
migration and refuses to run after it.

---

## 20. WhatsApp alerts (KwikEngage)

Two WhatsApp template messages about leads **shared with KOC** (Vendor → KOC and Dhruva → KOC) go to
the **KOC contacts** and, for Vendor → KOC, to that **vendor's contacts** (unless the vendor is
paused), each when its toggle for the alert is on. Templates and contacts are managed in the app:
[section 29](#29-whatsapp-templates-and-contacts-managed-in-the-app). Alerts when KOC → Vendors leads
are assigned to a vendor: [section 25](#25-whatsapp-alerts-to-vendors).

**1. Upload summary** (template row `upload_summary`; first seeded from `KWIKENGAGE_UPLOAD_SUMMARY_TEMPLATE_ID`,
template `vendor_already_present_leads`, message kind `upload_summary`), after every upload and single add:
`POST /vendor-to-koc/leads/bulk`, `POST /vendor-to-koc/leads`, `POST /dhruva/leads/bulk`, `POST /dhruva/leads`.

| | Value |
|---|---|
| {{1}} | The vendor's name, or `Dhruva` |
| {{2}} | Leads shared: every row sent in the upload (invalid rows and in-file duplicates included); 1 for a single add |
| {{3}} | Already present (not saved, [section 21](#21-already-with-koc-upload-check)): the phone is saved anywhere, the flow's own leads included |
| {{4}} | Uploaded to the CRM (saved) |

Sent even when nothing was saved. A single add sends it when the lead was saved (`1, 0, 1`) or is already
present (`1, 1, 0`, also a re-add of the flow's own lead); a 422 sends nothing. Who: Vendor → KOC → the vendor's contacts +
the KOC contacts; Dhruva → KOC (whoever adds it) → the Dhruva contacts (unless Dhruva is paused) + the KOC contacts. No branch: every contact with the
toggle on gets it, whatever its branches.

**2. Store visit** (template row `store_visit`; first seeded from `KWIKENGAGE_VISIT_TEMPLATE_ID`,
template `vendor_lead_visited_store1`, message kind
`store_visit`): a spin workflow row (every row with a phone counts as a visit) whose phone (last 10
digits) matches a Vendor → KOC lead, or any phone of a Dhruva → KOC lead, **shared before the visit**
(share date: the Vendor → KOC lead's `created_at`, the Dhruva lead's `sent_at`).

| | Value |
|---|---|
| {{1}} | The vendor's name, or `Dhruva` |
| {{2}} | `<lead name>, <phone>` (the shared lead's name, 10-digit phone), or just `<phone>` when it has no name |
| {{3}} | The visit's branch name; `our store` when unknown |
| {{4}} | The visit date (IST, "4 Dec 2026") |

- Found by the alert scan (every `VENDOR_ALERT_SCAN_SECONDS`, default 120; section 25), which reads
  only workflow rows created after go-live and in the last 7 days.
- **Go-live:** the first scan after deployment stores the time (`/status` → `store_visit_alerts_started`);
  earlier visits never alert.
- **Once per (visit, vendor or Dhruva, phone)**, through the ledger `crm_store_visit_alerts` (unique key):
  a vendor that shared the same phone twice gets one message per visit. A phone shared by two vendors
  alerts each of them (and the admins once per vendor).
- **Activity:** `Visited <branch> on <date>` (action and field `store_visit`, by `System`) is logged on
  every matching shared lead, whether or not a message was sent. Vendor logins see it on their own leads.
- Who: the contacts with the `store_visit` toggle on **whose branches include the visit's branch**:
  Vendor → KOC → the vendor's contacts (unless paused) + the KOC contacts; Dhruva → KOC → the Dhruva
  contacts (unless Dhruva is paused) + the KOC contacts. Ledger states: `alerted`, `alerts_off` (alerts disabled), `no_template` (the template is off
  or has no id), `vendor_off` (the vendor, or Dhruva, is paused and no KOC contact qualifies), `no_numbers` (nobody
  to send to). **No backlog:** a visit recorded while alerts were disabled or the template was off is
  never sent later.

No parameter is ever empty (a missing value is sent as `-`). These two replace the old admin per-lead
and bulk alerts (`KWIKENGAGE_LEAD_TEMPLATE_ID`, `KWIKENGAGE_BULK_TEMPLATE_ID` are no longer read; old
log rows keep the kinds `vendor_lead` / `vendor_bulk`).

Requests only **queue** the messages (`crm_whatsapp_messages`); a background worker sends
them within `WHATSAPP_WORKER_SECONDS` (default 15). Adding leads never waits for, or fails because of,
KwikEngage. Network errors, timeouts, 429 and 5xx are retried after 30 s, 2 min, 10 min and 30 min
(5 attempts); other errors (bad template, number or API key) fail at once. Messages older than 90 days
are deleted. `WHATSAPP_ALERTS_ENABLED=false` (the default) queues nothing: it stays the master switch
over the templates' on / off.

Admins: everything. View-only: the GETs. Vendor and Dhruva logins: 403.

| Method & path | What it does |
|---|---|
| `GET /whatsapp-alerts/status` | Settings check: `schema_problems` (`{table: {missing_columns, fix}}` for an alert table still in an older shape, `{}` when all is well; while `crm_whatsapp_messages` has one, `pending_messages` / `failed_messages` are `null`), `enabled`, `api_key_set` (the key is never returned), `phone_format`, `worker_seconds`, `templates` (as `GET /templates`, section 29), `active_koc_contacts`, `active_dhruva_contacts`, `active_vendor_contacts`, `vendors_paused`, `dhruva_paused`, `contacts_not_moved` (true: the old number lists have rows but there are no contacts: run the 2026-12-08 migration), `pending_messages`, `failed_messages`, `store_visit_alerts_started`, `store_visit_days` (7); for vendors: `vendor_assignment_alerts_enabled` (the `vendor_lead` or `vendor_bulk` template is on), `vendor_templates_required` (the same), `vendor_scan_seconds`, `vendor_new_lead_days` (7), `vendor_alerts_started` (`{source: {started_at, pairs}}`, see section 25) |
| `GET /whatsapp-alerts/messages` | `?status=pending\|sending\|sent\|failed&recipient_type=admin\|vendor\|dhruva&vendor_id=&kind=&page=&page_size=`, newest first. `recipient_type` (also `dhruva`): `admin` = a KOC contact, `vendor` = a vendor's contact, `dhruva` = a Dhruva contact; `recipient_id` is the contact (rows from before 2026-12-08: the old lists' ids, kept on each contact as `legacy_id`). Each item: `id, kind (upload_summary / store_visit / vendor_assigned / vendor_assigned_bulk / test; older rows: vendor_lead / vendor_bulk), recipient_type (admin / vendor), status, recipient_name, to_phone, template_id, parameters, source, lead_id, lead_key, lead_count, vendor_id, attempts, next_attempt_at, last_error, provider_status_code, provider_response, provider_message_id, created_at, sent_at` |
| `POST /whatsapp-alerts/messages/{id}/retry` | Failed messages only (else 409): back to the queue with fresh attempts |
| `GET /whatsapp-alerts/log` | The change log of contacts, templates and vendor / Dhruva pauses (section 29): `?kind=contact\|template\|vendor_paused\|dhruva_paused&vendor_id=&number_id=&page=&page_size=` (`number_id`: a contact id), newest first. Each item: `id, kind, action, number_id, vendor_id, before, after, actor_user_id, actor_name, created_at`. Rows from before 2026-12-08 keep their kinds `admin_number` / `vendor_number` / `vendor_alerts` (also filterable) and actions `alerts_on` / `alerts_off` |

| `GET /whatsapp-alerts/store-visit-alerts` | The store visit ledger: `?flow=vendor_to_koc\|dhruva&vendor_id=&state=&page=&page_size=`, newest first. Each item: `id, visit_id, flow, vendor_id (null for Dhruva), phone, lead_ids, branch, visited_at, state, message_id, message_count, created_at` |

In the message log, a store visit's `lead_key` is the workflow visit id and `lead_id` a matching shared
lead; an upload summary's `lead_count` is {{2}}.

`sent` means KwikEngage accepted the message (HTTP 2xx), not that WhatsApp delivered it.

Schema: the app creates the tables (`create_all`); on the existing database run, in this order:
`migrations/2026-12-04_vendor_whatsapp.sql`, `migrations/2026-12-07_vendor_lead_alerts_fix.sql`,
`migrations/2026-12-04_store_visit_alerts.sql`, then `migrations/2026-12-08_whatsapp_contacts_templates.sql`,
then `migrations/2026-12-09_whatsapp_dhruva_owner.sql` (section 29). Settings: `.env.example`.

**A table in an older shape** (its migration not run yet) no longer gives a 500: the message log, retry
and test sends (`crm_whatsapp_messages`) and `GET /vendor-lead-alerts` (`crm_vendor_lead_alerts`)
answer **503** with the table, its missing columns and the migration to run; `GET /status` still
answers, with `schema_problems`. At startup the server logs one ERROR line per table whose columns are
missing (`Schema check: table … lacks columns …; run migrations/…`). Old message rows (kinds
`vendor_lead` / `vendor_bulk`, from before December) list with every filter once the columns exist:
the migration gives them `recipient_type` `admin` and no `lead_key`.

---

## 21. Already with KOC (upload check)

A **new** Vendor → KOC or Dhruva → KOC lead whose phone is already anywhere in the database is **not
saved** ("already present"). The check runs on the upload preview, the bulk save and the single add of
both flows (Dhruva: admins' uploads too). Leads saved before are never checked, changed, flagged or
recorded. Code: `app/services/already_with_koc.py`.

**Duplicates vs already present** (since 2026-12-08): a **duplicate** is only a row repeating an earlier
row of the **same file** (same phone; a Dhruva lead without a phone: the same name and first event
date): skipped, not recorded. Everything saved before, the flow's own leads included (a re-upload, the
same vendor's lead with another name or city), is **already present**: recorded and counted below.

**Matching:** the last 10 digits of the phone (Dhruva: any of the lead's phone numbers). KOC "has" a phone when it is in:

| `matched_source` | Where | `matched_ref` | KOC first seen |
|---|---|---|---|
| `kwik` | Kwik Engage contacts (`crm_kwik_contacts`) with a send whose status is in `KWIK_BLOCKING_STATUSES` (default `accepted,delivered,seen`; **failed sends never count**), any date | contact id | earliest such send (its campaign is recorded) |
| `spin` | a workflow `spin_lead` row of **any date** (listed or not), or a CRM spin lead | workflow lead id, or `crm-<id>` | created at |
| `whatsapp` | International (WhatsApp) leads | sheet key | submitted at (else first seen) |
| `wedding` | wedding leads | sheet key | submitted at (else first seen) |
| `wedding_planner` | wedding plans | Plan ID | first seen |
| `dhruva` | Dhruva → KOC leads (any of a lead's phones), **archived too**. A Dhruva lead without a phone: a saved Dhruva lead without a phone with the same name and first event date (recorded with `phone` `""`) | Dhruva lead id | sent to KOC |
| `vendor_to_koc` | Vendor → KOC leads of **any vendor**, the uploading vendor's own too | Vendor → KOC lead id (admins see its vendor: `matched_vendor_id` / `matched_vendor_name`) | added |

Rows removed from their sheet and archived leads count. Several matches: the source recorded is
**where the phone was first seen** (the earliest "KOC first seen"); on a tie, or without a date, the
table's order (kwik, spin, whatsapp, wedding, wedding_planner, dhruva, vendor_to_koc). **Order of
checks:** field errors, then duplicates (in-file repeats, never recorded), then already present.

**Kwik data:** the check reads `crm_kwik_contacts` as the background sync left it; uploads never read the
sheet or wait for a sync (see `kwik_sync` in `GET /stats` for how fresh it is).
**Fail-open:** if the workflow database can't be read, the check goes on without it (a warning is
logged) and the lead is saved when nothing else matches.

**What uploaders see:** never where the phone was found (also not that it is their own or another
vendor's lead). Preview: Vendor → KOC rows get
`already_with_koc: true` and `already_with_koc_count`; Dhruva rows get `status: "already_with_koc"` and
`counts.already_with_koc`. Bulk save: `already_with_koc` (a count) next to `added`. Single add:
`409 {"detail": {"code": "already_with_koc", "message": "This lead is already with KOC, so it was not added."}}`.

**Record:** every refused lead of a bulk save or single add (not the preview) is stored in
`crm_upload_already_known`: `uploaded_by` (user id), `flow` (`vendor_to_koc` / `dhruva`), `vendor_id`
(the uploading vendor; `NULL` for Dhruva), `entry` (`bulk` / `manual`), `uploaded_at`, `name`, `phone`
(the matched 10 digits; `""` for a Dhruva lead without a phone), `raw_values` (the lead as sent),
`matched_source`, `matched_ref`, `koc_first_seen_at`, `campaign` (Kwik only). The matched vendor of a
`vendor_to_koc` match is worked out when reading (from the matched lead; no column, no migration).

### Kwik Engage contacts sync

The tab `KWIK_SHEET_TAB` (`Sheet1`) of the sheet `KWIK_SHEET_ID` (shared as Viewer with the service
account of `GOOGLE_SERVICE_ACCOUNT_FILE`) is copied into `crm_kwik_contacts`, one row per phone (last 10
digits): name, status, campaign and source of the latest send; per status the earliest send and its
campaign (`statuses`); `first_seen_at` (earliest Sent At), `last_seen_at` (latest Sent / Delivered /
Seen At); `sheet_rows`. **Every row is synced**, whatever its status (which statuses block is decided
when checking). Columns used: Name, Ph no, Status, Sent At, Delivered At, Seen At, Campaign, Source
(Campaign type and Campaign date are ignored). Phones that leave the sheet are kept.

It runs **only in the background**, every `KWIK_SYNC_MINUTES` (default 10; 0 = off). Runs are logged in
`crm_sheet_sync_runs` with source `kwik`. Empty `KWIK_SHEET_ID`: no Kwik sync and no Kwik matches.

- **Writes:** only new and changed phones (their `row_hash` differs), as a bulk upsert (MySQL
  `INSERT … ON DUPLICATE KEY UPDATE` on the unique phone). Unchanged phones are not written; the run's
  `inserted`, `updated` and `unchanged` say how many of each.
- **One sync at a time across all server processes:** a MySQL lock (`GET_LOCK('crm_kwik_sync', 0)`, held
  on its own connection for the whole sync; MySQL frees it if the process dies) plus a process lock. A
  process that can't take it skips that run. A scheduled run is also skipped when another process synced
  less than 90% of `KWIK_SYNC_MINUTES` ago, so several processes still give one sync per interval.

### Endpoints (prefix `/api/v1/already-with-koc`)

Admins and view-only logins; vendor and Dhruva logins: 403.

| Method and path | What |
|---|---|
| `GET /uploads` | The refused leads, newest first. Filters: `date_from`, `date_to` (upload day, India time), `flow` (`vendor_to_koc` / `dhruva`), `vendor_id` (repeatable), `matched_source` (repeatable: `kwik`, `spin`, `whatsapp`, `wedding`, `wedding_planner`, `dhruva`, `vendor_to_koc`), `page`, `page_size` (10, 25, 50, 100; default 25). Returns `{items: [{id, uploaded_at, uploaded_by, uploaded_by_name, flow, vendor_id, vendor_name ("Dhruva" for the Dhruva flow), entry, name, phone, raw_values, matched_source, matched_ref, matched_vendor_id, matched_vendor_name (both set for `vendor_to_koc` matches: whose lead it is), koc_first_seen_at, campaign}], total, page, page_size}` |
| `GET /uploads/export` | The same rows and filters, no paging: `format=xlsx` (default) or `csv`. Columns: Sl. No, Uploaded at, Uploaded by, Flow, Vendor, Entry, Name, Phone, Matched source (Dhruva → KOC / Vendors → KOC for the new sources), Matched ref, Matched vendor, KOC first seen, Campaign, Uploaded values. Times in India time. Over 50,000 rows: 400 |
| `GET /stats` | KPIs for `date_from` / `date_to`, `flow`, `vendor_id` (`matched_source` is ignored), and the Kwik sync's freshness: see below |

**Stats response:**

```json
{
  "uploaded_rows": 6, "new_saved": 3, "already_known": 3, "already_known_pct": 50.0,
  "by_source": [{"source": "kwik", "count": 1, "pct": 16.7}, {"source": "spin", "count": 1, "pct": 16.7},
                {"source": "whatsapp", "count": 1, "pct": 16.7}, {"source": "wedding", "count": 0, "pct": 0.0},
                {"source": "wedding_planner", "count": 0, "pct": 0.0}, {"source": "dhruva", "count": 0, "pct": 0.0},
                {"source": "vendor_to_koc", "count": 0, "pct": 0.0}],
  "checked_from": "2026-12-03",
  "by_vendor": [{"flow": "vendor_to_koc", "vendor_id": 2, "vendor_name": "Phodeo", "uploaded_rows": 3,
                 "new_saved": 1, "already_known": 2, "already_known_pct": 66.7, "by_source": ["…"]},
                {"flow": "dhruva", "vendor_id": null, "vendor_name": "Dhruva", "uploaded_rows": 3,
                 "new_saved": 2, "already_known": 1, "already_known_pct": 33.3, "by_source": ["…"]}],
  "kwik_sync": {"last_success_at": "2026-12-03T07:20:11+00:00", "rows_read": 118020, "contacts": 53409,
                "stale": false, "stale_after_minutes": 60}
}
```

- `uploaded_rows` = `new_saved` + `already_known`; percentages are of `uploaded_rows`. In-file
  duplicates and rows with errors are neither. Since 2026-12-08 re-uploads of a flow's own leads count
  in `already_known` (sources `dhruva`, `vendor_to_koc`), so totals from that day on are higher.
- `new_saved`: Vendor → KOC and Dhruva → KOC leads created (bulk upload and single add; archived Dhruva
  leads too) in the period **and on or after `ALREADY_WITH_KOC_FROM`** (India day the check went live;
  older leads were never checked). Set it to the deployment day.
- `by_vendor`: one row per vendor with any upload, Dhruva as its own row, most uploaded rows first.
- `kwik_sync`: the last successful Kwik sync (`last_success_at`, UTC; `rows_read`: sheet rows it read),
  `contacts` (phones in `crm_kwik_contacts`) and `stale`: `true` when there is no successful sync or it
  is older than `KWIK_STALE_MINUTES` (60); Kwik matches are then based on older data.

Schema: `migrations/2026-12-03_already_with_koc.sql`. Settings: `.env.example`.

---

## 22. Spin assignment rules

Admins edit three kinds of rules for **spin** leads in the CRM (the first two replace the `.env`
settings `WEDDING_GIFTS_VENDOR_NAME` / `WEDDING_GIFTS_FROM` and `SPIN_VENDOR_SERVICES`; the third gives
the Branches page vendors dates):

- **Partner rules** (`crm_partner_rules`): a spin lead whose services (main service or Other wedding
  services, [below](#main-service)) contain the rule's **keyword** (any case, anywhere in the text) and whose
  **received date** (workflow `created_at`, or the upload's Created) is in the rule's dates also goes
  to the rule's vendor, **next to** its main vendor (`vendor_source: "partner"`). `active_from` is
  included, `active_to` excluded, `active_to: null` = no end. A lead without a received date gets no
  partner. Only active vendors; a vendor matched by several rules is added once. Partners are not
  checked against service conditions.
- **Service conditions** (`crm_vendor_service_conditions`): a vendor with a condition gets spin leads
  **automatically** (branch / area rules) only when one of the lead's services names one of its
  keywords (any case, whole words: `photography` matches `Photography & Videography`). `[]` = never
  automatically. No condition = every spin lead its rules give it. Otherwise the lead gets **no**
  automatic vendor (no fall-through), as described in [section 19](#spin-service-rule).
- **Branch vendor rules** (`crm_branch_vendor_rules`): a spin lead's **branch vendor** is the vendor of
  its branch's rule whose dates contain the lead's **received date**: `active_from` included
  (`null` = from the beginning), `active_to` excluded (`null` = no end). One rule per branch at any
  time. The rule's vendor is then the lead's automatic main vendor (`vendor_source: "branch"`), so the
  service condition still applies and partners are still added. No rule for the branch and date (or no
  received date): the vendor picked on the Branches page (`crm_branches.vendor_id`), else the area
  rules, as before. An inactive rule vendor: the area rules (as an inactive Branches page vendor).
  A change from a date never moves leads received before it.

Manual choices still win ([section 19](#who-has-a-lead)): manual vendors replace the automatic one but
partners are still added; a vendor removed from a lead never comes back from a rule; Unassigned leads
get nobody. Other sources (whatsapp, wedding, wedding planner) are unaffected.

A spin lead these rules leave with **no vendor** says why in `crm.unassigned_reason` (`vendor_removed`,
`vendor_paused`, `service_not_taken`, `vendor_inactive`, `no_branch_vendor`; see
[section 19](#why-a-spin-lead-has-no-vendor-unassigned_reason)). Its `suggested_vendor` is `null` when
the area rules' vendor's service condition rejects the lead.

### Main service

Since 2026-12-17 partner rules and service conditions match a spin lead's **main service**
(`additional_details.service`: `Wedding Cards`, `Invitations for Other Occasions`,
`Photography & Videography`, `Return Gifts`, `Gift Hampers`, `Wedding Decor` …) **together with** its
Other wedding services, with the same matching as before (partner keywords anywhere in the text,
condition keywords as whole words). Workflow rows and leads uploaded in the CRM (the template's
**Service** column) alike.

- One value is matched: `"<main service>, <Other wedding services>"`; the main service is left out
  when empty or already one of the Other wedding services.
- `Wedding Gifts & Return Gifts` does not occur in `Return Gifts` or `Gift Hampers`, so a gift partner
  rule catches gift main services only with keywords such as `Return Gifts` (which also matches
  `Wedding Gifts & Return Gifts`) and `Gift Hampers`.
- Assignment is computed when read, so this applies to older leads too (partner rules stay limited by
  their dates). Example: a lead with main service `Photography & Videography` and Other wedding
  services `Not Interested` now gets its branch vendor Phodeo.
- Vendor logins see the main service in their Other wedding services when it is one of theirs
  ([section 26](#26-vendor-logins-only-their-own-other-wedding-services)). The **Service** column itself
  is unchanged for everyone.

**Applies at once:** nothing is stored per lead; every change clears the caches, so the spin list,
vendor visibility, `GET /leads/spin/{key}/crm`, stats and exports show it on the next request (other
server processes within `DATA_VERSION_REUSE_SECONDS`). Old and new leads alike: ending a rule keeps it
for leads received before the end; to take a partner off older leads, edit the rule's dates.

**Fallback:** while a table has **no rows at all**, the old settings apply (`fallback: true` in
`GET /assignment-rules`). The first change to an empty table first copies its settings into rows
(logged with `"copied_from_settings": true`), so that change alters only what it names. Ended rules
and removed conditions keep their rows, so the settings never come back.
Branch vendor rules: while a branch has no rule, its Branches page vendor applies (`fallback.branch_vendor_rules`
is `true` while the table has no rows at all).
Migration `migrations/2026-12-03_assignment_rules.sql` creates the tables and seeds today's behaviour:
Kraftyz for `Wedding Gifts & Return Gifts` from 2026-11-21 00:00 India time, open-ended; Phodeo / OHP:
`photography`, `videography`; RJ: those and `not interested`. Checked on production data (2026-12-03):
all 2,123 spin leads get the same vendors as with the settings.
Migration `migrations/2026-12-04_branch_vendor_rules.sql` creates `crm_branch_vendor_rules` and seeds:
every branch one open-ended rule with its current vendor (Chamrajpet RJ; Hoodi, Jayanagar, Bommasandra
Phodeo; Hyderabad ×2, Visakhapatnam, Hubballi, Mysore, Chitradurga OHP), except **HSR Layout** and
**Sahakar Nagar**: Phodeo until **5 Dec 2026 00:00 India time**, **OHP** from then. Checked on
production data (2026-12-04): all 2,155 spin leads (all received before 5 Dec) keep exactly their
vendors (RJ 414, Phodeo 635, OHP 732, Kraftyz 138).

**Who:** admins read and change; view-only logins read (writes: 403); vendor and Dhruva logins: 403.

**Times:** India time. Send `"2026-11-21T00:00"` (no offset = India time; an offset such as `Z` is
respected); answers give `"2026-11-21T00:00:00+05:30"`. Stored as UTC.

### Endpoints (prefix `/api/v1/assignment-rules`)

| Method | Path | Who | What |
|---|---|---|---|
| GET | `` | admin, view-only | everything: `{partner_rules, service_conditions, branch_vendor_rules, fallback: {partner_rules, service_conditions, branch_vendor_rules}}` |
| GET | `/vendors/{vendor_id}` | admin, view-only | the same, for one vendor (404: unknown vendor) |
| GET | `/partner-rules?vendor_id=&status=all\|active\|upcoming\|ended` | admin, view-only | partner rules, by keyword, vendor and start |
| POST | `/partner-rules` | admin | create (201) |
| PATCH | `/partner-rules/{id}` | admin | change the fields sent |
| POST | `/partner-rules/{id}/end` | admin | end now |
| GET | `/service-conditions` | admin, view-only | every vendor's condition |
| PUT | `/service-conditions/{vendor_id}` | admin | set one vendor's keywords |
| DELETE | `/service-conditions/{vendor_id}` | admin | remove one vendor's condition |
| PUT | `/service-conditions` | admin | several vendors at once, all or nothing |
| GET | `/branch-vendor-rules?branch_id=&vendor_id=&status=all\|active\|upcoming\|ended` | admin, view-only | branch vendor rules, by branch and start |
| POST | `/branch-vendor-rules` | admin | create (201) |
| PATCH | `/branch-vendor-rules/{id}` | admin | change the fields sent |
| POST | `/branch-vendor-rules/{id}/end` | admin | end now |
| GET | `/log?page=&page_size=&kind=&vendor_id=` | admin, view-only | the change log, newest first |

#### Partner rules

```json
// POST /partner-rules   (unknown fields: 422)
{"keyword": "Wedding Gifts & Return Gifts", "vendor_id": 5,
 "active_from": "2026-11-21T00:00",          // optional, default: now
 "active_to": null}                           // optional, null = no end

// answer (also each item of GET /partner-rules)
{"id": 1, "keyword": "Wedding Gifts & Return Gifts", "vendor_id": 5, "vendor_name": "Kraftyz",
 "vendor_is_active": true, "active_from": "2026-11-21T00:00:00+05:30", "active_to": null,
 "status": "active",                          // upcoming | active | ended
 "created_by": 1, "created_at": "...+05:30", "updated_by": 1, "updated_at": "...+05:30"}
```

- The vendor is chosen by id and must be **active** (422 otherwise). Keyword: 1–200 characters,
  spaces collapsed. `active_to` must be after `active_from` (422).
- **Overlaps:** 409 when another rule for the same keyword (any case and spacing) and the same vendor
  has dates that overlap (back-to-back is fine: one's `active_to` = the next one's `active_from`).
- `PATCH`: send any of `keyword`, `vendor_id`, `active_from`, `active_to` (`active_to: null` = no end);
  `{}` or `null` for the other three: 422. Same checks as create; 404: unknown rule.
- `POST /{id}/end`: `active_to` = now; a rule that hasn't started yet gets `active_to = active_from`, so
  it never applies. 409 when it has already ended. Rules are never deleted.
- `status`: `ended` when `active_to` has passed (or equals `active_from`), `upcoming` before
  `active_from`, otherwise `active`.

#### Service conditions

```json
// GET /service-conditions: every vendor
[{"vendor_id": 2, "vendor_name": "Phodeo", "vendor_is_active": true,
  "keywords": ["photography", "videography"],   // null = no condition
  "source": "table",                             // "table", "settings" (the fallback) or null
  "updated_by": 1, "updated_at": "...+05:30"}]

// PUT /service-conditions/2          -> that vendor's item
{"keywords": ["photography", "videography"]}   // [] = never automatically; at most 50, each 1–100 characters

// PUT /service-conditions            -> the whole list
{"conditions": [{"vendor_id": 2, "keywords": ["photography"]},
                {"vendor_id": 3, "keywords": null}]}       // null = remove the condition
```

- Setting needs an active vendor (422 otherwise; unknown vendor 422). Keywords are trimmed and
  de-duplicated (any case).
- `DELETE /service-conditions/{vendor_id}`: no condition any more (the row stays, inactive).
- Bulk: each vendor at most once (422); if any item is invalid nothing is saved. Vendors not listed are
  unchanged. Setting the same keywords again is not logged.

#### Branch vendor rules

```json
// POST /branch-vendor-rules   (unknown fields: 422)
{"branch_id": 2, "vendor_id": 3,
 "active_from": "2026-12-05T00:00",          // optional, default: now
 "active_to": null,                           // optional, null = no end
 "from_beginning": false}                     // true: no start (every lead received before active_to)

// answer (also each item of GET /branch-vendor-rules)
{"id": 9, "branch_id": 2, "branch_name": "HSR Layout", "vendor_id": 3, "vendor_name": "OHP",
 "vendor_is_active": true, "active_from": "2026-12-05T00:00:00+05:30",   // null = from the beginning
 "active_to": null, "status": "upcoming",    // upcoming | active | ended
 "created_by": 1, "created_at": "...+05:30", "updated_by": 1, "updated_at": "...+05:30"}
```

- Unknown branch, unknown or inactive vendor, `active_to` not after `active_from`: 422.
- **Overlaps:** 409 when another rule of the same branch has dates that overlap (whatever its vendor;
  back-to-back is fine). To change a branch's vendor from a date, end or shorten the current rule
  (`PATCH {"active_to": ...}`) and add the new one, or use the Branches page (from now).
- `PATCH`: any of `vendor_id`, `active_from` (`null` = from the beginning), `active_to` (`null` = no
  end); `vendor_id: null` or `{}`: 422. The branch can't change (end the rule, add another).
- `POST /{id}/end`: `active_to` = now (not started yet: `active_to = active_from`, never applies); 409
  when already ended. Leads received from then on that no rule covers get the Branches page vendor /
  the area rules. Rules are never deleted.

**Branches page** (`GET` / `PATCH /branches`, admins):

- `GET /branches` gives each branch's vendor **in force now**: `vendor` (the rule in force, else the
  Branches page vendor), `vendor_source` (`"rule"`, `"branch"` or `null`), `vendor_rule_id`,
  `vendor_since` (the rule's start; `null` = from the beginning), `next_vendor_change`
  (`{rule_id, vendor, from}` of the next rule to start, or `null`), and `auto_vendor` (the area rules,
  when no vendor is in force).
- `PATCH /branches/{id}` with `vendor_id` changes the vendor **from now**: the rule in force ends now
  and a new one starts now (until the next scheduled rule, if any). A branch without rules first gets a
  rule from the beginning until now with its current vendor, so leads already received keep it.
  `vendor_id: null` = automatic from now (the area rules; the current rule just ends). The same vendor
  again: nothing changes. The Branches page vendor (`crm_branches.vendor_id`) is set too (the fallback).
  Logged like the API (`kind: "branch_vendor"`, `after.from_branches_page: true`). An inactive vendor:
  422.

#### Change log

```json
// GET /log?kind=partner_rule&vendor_id=5&page=1&page_size=25   (page_size 10, 25, 50 or 100)
{"items": [{"id": 7, "kind": "partner_rule",    // partner_rule | service_condition | branch_vendor
            "rule_id": 1, "vendor_id": 5, "vendor_name": "Kraftyz",
            "branch_id": null, "branch_name": null,   // branch_vendor: the rule's branch
            "action": "updated",                  // created | updated | ended (rules); set | removed (conditions)
            "before": {"keyword": "...", "vendor_id": 5, "active_from": "...+05:30", "active_to": null},
            "after":  {"keyword": "...", "vendor_id": 5, "active_from": "...+05:30", "active_to": "...+05:30"},
            "actor_user_id": 1, "actor_name": "Admin", "created_at": "...+05:30"}],
 "total": 1, "page": 1, "page_size": 25}
```

Conditions log `{"keywords": [...]}` (`null` = no condition). Branch vendor rules log
`{"branch_id", "vendor_id", "active_from", "active_to"}`. Rows seeded by the migrations are logged with
`actor_name: "migration"`.

---

## 23. Search in lead lists

`search` works the same way in every lead list: Spin (workflow and CRM leads), International
(WhatsApp), Wedding, Wedding planner, Vendor → KOC, Dhruva → KOC and KOC → Dhruva. The list, its
stats and its export always agree.

**What matches** (any case, partial: "contains"):

- **Name, email and city**, where the source has them. Spin: the lead's branch city too (`mysore`
  finds every lead of the Mysore branch). The fields each list searched before stay searchable
  (occasion, plan ID, venue, notes, Spin's other fields…).
- **Phone**, when the text looks like a phone number (digits with spaces, `+`, `-`, brackets or dots,
  3 or more digits): compared on digits only. An Indian prefix typed in front is dropped: `+91`,
  `0091`, `91 `, a leading `0`, or `91` before 10 more digits. So `958422`, `95842 21234`,
  `95842-21234`, `+91 95842 21234` and `919584221234` all find `9584221234`, whether it is stored with
  the country code or not. Other text never matches phones (`KOC-QP6J5A` no longer matches every phone
  containing `65`), and neither do fewer than 3 digits.

**Order while searching** (replaces `sort` / `order`, in the list and in the export):

1. the name starts with the text (`ni`, `NITESH` → "Nitesh mahawar");
2. a word in the name starts with it ("Amit Nitesh");
3. the name contains it ("Vinitesh Rao");
4. anything else matched (phone, email, city, other fields);

then newest first within each group (arrival: Spin / KOC → Dhruva / Vendor → KOC / Dhruva →
`created_at`, International / Wedding → submitted, or first seen when blank, Planner → updated in the
sheet), then the higher id.
International has no names: newest first. Spin and KOC → Dhruva rank workflow and CRM leads
together, and paging runs over that ranked list. Without `search` every list keeps its own sort
([newest first by default](#24-default-order-of-the-lists-newest-first)).

---

## 24. Default order of the lists (newest first)

Every lead list opens newest first. With no `sort` (and no `search`; see [Search](#23-search-in-lead-lists)):

| List | Default order | "Arrived" means |
|---|---|---|
| Spin (`/spin-leads`) | Newest first | `created_at`: the workflow row's, or the CRM lead's (added / imported) |
| KOC → Dhruva (`/koc-to-dhruva/leads`) | Newest first | `created_at` ("Received"): the workflow row's, or the upload's |
| International (`/whatsapp-leads`) | `sort=submitted_at`, `order=desc` | The sheet's submission time; **first seen** when it is blank |
| Wedding (`/wedding-leads`) | `sort=submitted_at`, `order=desc` | The sheet's timestamp; **first seen** when it is blank |
| Wedding planner (`/wedding-plans`) | `sort=updated`, `order=desc` (Recently updated) | The sheet's "Last updated" |
| Vendor → KOC (`/vendor-to-koc/leads`) | `sort=created_at`, `order=desc` | When it was uploaded or added |
| Dhruva (`/dhruva/leads`) | `sort=created_at`, `order=desc` | When it was uploaded or added |

Leads with the same time (one upload, one sheet sync) are ordered by id, the higher first.

**Spin and KOC → Dhruva (changed 2026-12-03):** CRM leads (added / imported history, KOC → Dhruva
uploads) and workflow leads are sorted **together** by the chosen `sort`, then paged; `total`
covers both. Before, every CRM lead came first, whatever the sort, so the 1,760 imported history
leads pushed the newest workflow leads to page 177. Also:

- No `sort`: newest first, whatever `order` says (before: the oldest id first).
- Any `sort` (a column or `additional_details.<key>`) orders CRM and workflow leads alike; empty
  values last in both directions; ties: the higher id first (`desc`) or the lower (`asc`).
- KOC → Dhruva also takes `sort=received` (the "Received" column, the screen's "Oldest first"),
  which used to answer `400 Invalid sort column`.
- The export follows the same order. A vendor login gets its own leads in the same order.
- The sort values of every matching workflow lead are read in one light query (no rows), and only
  the page's rows are loaded. Without filters they are kept for 60 seconds and refreshed in the
  background, as the pages were, so a new workflow lead shows within about a minute.

**International and Wedding: blank sheet timestamps (2026-12-03).** A lead whose sheet timestamp is
empty, or can't be read, uses when the CRM first saw it (`first_seen_at`) as its arrival: in
"Newest first" (`sort=submitted_at`), in the `date_from` / `date_to` filter, in `last_7_days` and on
the dashboards. Before, it sorted last and was never in a period. The lead's `submitted_at` field
itself stays as the sheet has it (`null`).

**Sheet sync reads more timestamps (2026-12-04):**
- Wedding: when the sheet has no "Timestamp" header, the untitled first column (read as
  `Column 1`) gives `submitted_at`. The lead key still uses the "Timestamp" header's text (none),
  so existing leads keep their keys and CRM details.
- International: hour `24` means midnight of the next day: `17/08/2026, 24:39:25 IST` is 18 Aug
  00:39:25 IST. A row whose sheet text is unchanged but now reads as a different time is updated
  on the next sync.

---

## 25. WhatsApp alerts to vendors

When a **KOC → Vendors lead** (Spin, International, Wedding, Wedding planner) is **assigned to a
vendor**, by the automatic rules (sheet, branch, area, partner) or by an admin, the **vendor's contacts**
(unless the vendor is paused) and any **KOC contact** with the toggle on get a WhatsApp template
message (Dhruva contacts never), through the same outbox, worker, retries and delivery tracking as
[section 20](#20-whatsapp-alerts-kwikengage) (`recipient_type` `vendor` / `admin` in the message log).
Who gets what: [section 29](#29-whatsapp-templates-and-contacts-managed-in-the-app).

**Per contact:** each contact gets the new leads of its branches (a Spin lead has the workflow branch;
International, Wedding and planner leads have none and go to every branch list): one lead → the
`vendor_lead` template (if its `vendor_lead` toggle is on); several → one summary, `vendor_bulk` (if its
`vendor_bulk` toggle is on). So two contacts of one vendor may get different messages for the same scan.

**Off while both vendor templates are off** (template rows `vendor_lead` and `vendor_bulk`, section 29;
seeded on from the .env only when `VENDOR_ASSIGNMENT_ALERTS_ENABLED=true` and the ids are set; the
default is off). While both are off:

- no "new lead assigned" alert is queued and nothing is recorded in `crm_vendor_lead_alerts`, whether
  from an admin's assignment, a single add, an upload or the scan;
- the scan doesn't read the assignments at all; it still runs every `VENDOR_ALERT_SCAN_SECONDS` for
  the store visit check of [section 20](#20-whatsapp-alerts-kwikengage);
- `GET /whatsapp-alerts/status` returns `vendor_assignment_alerts_enabled: false` and
  `vendor_templates_required: false`;
- contacts, pauses, test sends, store visit alerts and upload summaries work as before.

Turn one on (`PATCH /templates/vendor_lead` or `/vendor_bulk` with `{enabled: true}`) to start. A source
that never started starts at the next scan (go-live then: nothing before it alerts). A source that had
started before (on, then off, then on again) keeps its go-live: assignments made while off are new
pairs then, with the usual rules (automatic ones alert only for leads that arrived in the last 7 days).

| What | Template row (first seeded from) | Parameters |
|---|---|---|
| One lead for the contact | `vendor_lead` (`KWIKENGAGE_VENDOR_LEAD_TEMPLATE_ID`) | {{1}} vendor · {{2}} lead name (the phone when there is no name) · {{3}} lead phone · {{4}} city · {{5}} source · {{6}} date (IST, "4 Dec 2026") |
| Several at once (one upload, one scan) | `vendor_bulk` (`KWIKENGAGE_VENDOR_BULK_TEMPLATE_ID`) | {{1}} date · {{2}} vendor · {{3}} number of leads · {{4}} per source ("Spin 3, Wedding 1") |

City: Spin → the lead's city, else its branch's city; International → the country; Wedding → city;
Planner → wedding city, else home city. Source: `Spin`, `International`, `Wedding`, `Wedding planner`.
Missing values are sent as `-`. Message kinds: `vendor_assigned`, `vendor_assigned_bulk`.

**When a vendor is alerted**

| How the lead reached the vendor | Alerted |
|---|---|
| An admin assigns it (`PUT /leads/{source}/{key}/crm` with `vendor_id` / `vendor_ids` / `assigned_to: "automatic"`, `POST /leads/{source}/{key}/vendors/{vendor_id}`) or adds one lead (`POST /crm-leads/{source}`) | At once, whatever the lead's age: one message per new vendor |
| An upload (`POST /crm-leads/{source}/import`) | At once: one summary per vendor (one lead: the per-lead message). Only leads that arrived in the last 7 days |
| Automatically (a new sheet row, a new spin workflow lead, a rule change) | At the next scan: every `VENDOR_ALERT_SCAN_SECONDS` (default 120; 0 = off) and right after each scheduled sheet sync that changed something. One summary per vendor per scan. Only leads that arrived in the last 7 days and after go-live |

- **Never twice** for the same lead and vendor: each (lead, vendor) pair is recorded once in
  `crm_vendor_lead_alerts` (unique key), with what happened. Taking a lead away and giving it back
  sends nothing new. Safe with several server processes (unique key, plus a MySQL lock so one process
  scans at a time).
- **Go-live, per source:** the first scan after deployment records every (lead, vendor) pair that
  exists then as `baseline` (nothing is sent) and keeps the time (`/status` →
  `vendor_alerts_started`). A lead the CRM saw before that time never alerts automatically.
- **Arrived:** Spin → `created_at` (the workflow's, or the uploaded "Received"); International and
  Wedding → the sheet's submitted time (first seen when blank); Planner → first seen.
- **No backlog:** new assignments that nobody gets are recorded and **not** sent later:
  `alerts_off` (`WHATSAPP_ALERTS_ENABLED=false`), `no_template` (a contact would get it but the template
  it needs is off), `vendor_off` (the vendor is paused and no KOC contact gets it), `no_numbers` (no
  active contact with the toggle on and the branch). `alerted` when at least one contact got it; the
  ledger's `message_id` is the first message covering the lead and `message_count` how many did. An
  admin's own assignment of a lead not alerted yet still alerts later.
- Removed and archived leads, and inactive vendors, are never alerted. Alerts never slow down or fail
  the assignment itself.

**Admin API** (prefix `/api/v1/whatsapp-alerts`). Admins: everything. View-only: the GETs. Vendor and
Dhruva logins: 403. Every change applies at once and is logged in `GET /whatsapp-alerts/log`.

| Method & path | What it does |
|---|---|
| `GET /vendor-lead-alerts` | Why a vendor was or wasn't alerted: `?vendor_id=&source=&lead_key=&state=&page=&page_size=`, newest first. Each item: `id, source, lead_key, vendor_id, state (alerted / baseline / old_lead / alerts_off / vendor_off / no_numbers / no_template), how (manual / sheet / branch / suggested / partner), trigger (baseline / scan / manual / added / import), message_id, message_count, actor_user_id, created_at, updated_at` |

Contacts, templates and vendor pauses: [section 29](#29-whatsapp-templates-and-contacts-managed-in-the-app).
Vendor contacts also get the upload summary and store visit alerts of their Vendor → KOC leads
(section 20); pausing the vendor stops those too (KOC contacts still get them).

Settings: `VENDOR_ALERT_SCAN_SECONDS` (it also runs the store visit check of section 20);
`VENDOR_ASSIGNMENT_ALERTS_ENABLED`, `KWIKENGAGE_VENDOR_LEAD_TEMPLATE_ID` and
`KWIKENGAGE_VENDOR_BULK_TEMPLATE_ID` only seed the template rows (section 29); plus the section 20 ones
(`WHATSAPP_ALERTS_ENABLED`, the API key, phone format).

Schema: `migrations/2026-12-04_vendor_whatsapp.sql`. Run it **before** deploying: the new code reads two
new columns of `crm_whatsapp_messages` (`recipient_type`, `lead_key`). Then
`migrations/2026-12-07_vendor_lead_alerts_fix.sql`: production's `crm_vendor_lead_alerts` was created on
2026-12-03 by an earlier development version (columns `seen_at`, `queued`), and the first migration's
`CREATE TABLE IF NOT EXISTS` leaves it so. The fix renames it to `crm_vendor_lead_alerts_old_shape`
(0 rows) and creates the table the code uses; it does nothing when the table is already right.

**The scan and the store visits:** each scan handles the sources one by one; a source that fails (for
example this table in the old shape) is logged (`Vendor alerts scan: spin failed (crm_vendor_lead_alerts
lacks …: run migrations/…)`) and tried again at the next scan, and the store visit check still runs.
Until 2026-12-07 one failing source stopped the whole scan before the store visit check, so its go-live
was never stored ("Not started yet").

---

## 26. Vendor logins: only their own Other wedding services

On **spin** leads, a **vendor login** sees only the Other wedding services (`otherWeddingServices`)
that **its own rules match**. Admins and view-only logins see everything, as before; Dhruva logins
don't read spin leads (403), as before.

**A vendor's services** (matched as the assignment matches them):

- the keywords of its **service condition** ([section 22](#22-spin-assignment-rules); while that table
  has no rows, `SPIN_VENDOR_SERVICES`), matched as whole words, any case: `photography` covers
  `Photography & Videography`;
- the keywords of its **partner rules**, whatever their dates (while that table has no rows, the
  gifts setting), matched anywhere in the service, any case: `Wedding Gifts & Return Gifts` for Lucksh.

**What a vendor login sees of a lead's value:**

- Only the services that match its own keywords. Services no keyword of its own matches (Wedding Decor,
  Makeup Artists, another vendor's) are left out.
- The lead's **main service** (`additional_details.service`) is added **first** when it matches the
  vendor's keywords (not twice when it is already listed): Lucksh on a lead with main service
  `Gift Hampers` and Other wedding services `Wedding Invitations` sees `Gift Hampers`. The **Service**
  column itself is never changed.
- **Not Interested** is always kept, for every vendor.
- When **none** of the lead's services match, main service included (a lead assigned by hand, or a
  vendor with no condition and no partner rule, or a paused condition and no partner rule), the
  **whole value** is shown. Not Interested alone doesn't count as a match.

With Phodeo / OHP: photography, videography; RJ: also not interested; Lucksh: the gifts partner rule:

| Value | Phodeo / OHP | Lucksh | RJ |
|---|---|---|---|
| `Photography & Videography, Wedding Gifts & Return Gifts, Makeup Artists` | `Photography & Videography` | `Wedding Gifts & Return Gifts` | `Photography & Videography` |
| `Not Interested, Photography & Videography, Wedding Decor` | `Not Interested, Photography & Videography` | unchanged (none match) | `Not Interested, Photography & Videography` |
| `Not Interested, Makeup Artists` | unchanged (none match) | unchanged (none match) | `Not Interested` |

**Where:**

| Place | For a vendor login |
|---|---|
| `GET /spin-leads` items (list, lead panel, search suggestions) | `additional_details.otherWeddingServices` as above (kept services joined with `", "`; nothing left out: the value as it is) |
| `GET /crm-leads/spin/export` | the same in the Other wedding services column |
| `GET /spin-leads/filter-options` | `other_services`: each service of what its own leads show, with its count |
| `other_services` filter (list, stats, export) | matches what the vendor sees: Phodeo filtering `decor` finds nothing on a lead where it also has photography |
| `search` (list, stats, export) | the Other wedding services text is searched as the vendor sees it; every other field as before |

Vendors have no other endpoint returning a spin lead's services (`GET /crm-leads/spin/{key}` is for
admins and view-only logins). The lead itself is unchanged: the assignment rules still read the full value.

---

## 27. Update "Did not pick call"

A new Update value, `did_not_pick_call` (label **Did not pick call**), in every flow: KOC → Vendors
(spin, WhatsApp, wedding, planner), Vendor → KOC, Dhruva and KOC → Dhruva. No migration: every
`update_status` column is a plain `varchar(30)` with no enum or check constraint.

| Where | What changed |
|---|---|
| Saving (`PUT /leads/{source}/{key}/crm`, `PATCH /vendor-to-koc/leads/{id}`, `PATCH /dhruva/leads/{id}`, `PUT /koc-to-dhruva/leads/{key}/crm`) | `did_not_pick_call` is accepted |
| Filters (`update_status`, every list, stats and export) | `did_not_pick_call` can be picked; filter-options `updates` list it |
| KPIs and dashboards | a `did_not_pick_call` count everywhere the other Update counts are; now **9 counts** (pending + 8 values) that still add up to `total` |
| Exports | the label `Did not pick call`; it uploads back |
| Uploads (KOC → Vendors sources, Dhruva) | the code, the label, and `Didnt pickup call`, `Didn't pickup call`, `Did not pick`, `Not reachable`, `Non reachable`, `Switched off` (any case; spaces and punctuation ignored) |
| Several vendors per lead | the overall Update ranks it just after `will_call_back`: converted, purchased with us, interested, will call back, **did not pick call**, not converted, purchased elsewhere, not interested |
| Follow-up reminders | an **open** status: its follow-ups stay in `/reminders/follow-ups` and are "due" (only converted / not converted / purchased / not interested close a lead) |
| The vendor-sheet migration (`scripts/migrate_lead_vendors.py`) | from now on maps `Didnt pickup call`, `Non reachable`, `Not reachable`, `Switched off` to `did_not_pick_call` |

Existing data is not changed: leads already saved as `will_call_back` (including those the vendor-sheet
migration mapped from "Didnt pickup call" / "Non reachable" before this change) keep that value.
The Vendor → KOC dashboard's `funnel.engaged` still counts interested, will call back and converted only.

---

## 28. Filtered lists: caching and the background warm-up

Vendor logins (OHP, Phodeo) found the filtered Spin list slow: only the unfiltered first page was
cached. The list, its stats and the filter options now reuse these, with the **same answers** as
before (the total still comes with the first page):

| What | Kept until |
|---|---|
| Every matching workflow lead of a filtered list (its sort values; for a search, its rank) | the workflow `spin_lead` table changes. The key holds every filter, including the lead ids the CRM filters and the login's visibility turned into, so a CRM change asks for another entry. `GET /spin-leads/stats` reads the same entry: the stats and the first page cost one workflow query between them |
| The page's rows | read every time, without a second `count(*)` (the total is already known) |
| A vendor login's own copies (Update, amounts) and hot flags | `crm_lead_meta` / `crm_hot_leads` change (read from the cached whole table instead of a query per request) |
| The spin rows behind vendor assignment, the vendor services view and the filter options | `crm_spin_leads`, `crm_branches` or the workflow table change (was: re-read on every request) |
| A login's vendor (`crm_vendor_users`) | 30 s, or at once when this server process changes a link (users, vendor logins). Another process sees a link change within 30 s |

"Changes" are read from the data versions ([section 22](#22-spin-assignment-rules); re-read at
most every `DATA_VERSION_REUSE_SECONDS`), so an edit by anyone (another process, a script, manual
SQL) shows within that time. Exports and scripts still read everything fresh. Caches are in memory,
per server process.

**Background warm-up** (`CACHE_WARM_SECONDS`, default 30; 0 = off; values under 30 count as 30): every
interval, one server process reads the data versions of the lead tables and the workflow table and,
**only when they changed** since its last warm-up, rebuilds the vendor assignment map of every
source and the Spin list's default first page, so the first visitor after a change doesn't wait for
them. One process at a time does it: the one holding the MySQL lock `crm_cache_warm` (`GET_LOCK` on a
connection it keeps; MySQL frees the lock if that process dies, and another process takes over at its
next check). With several worker processes only the lock holder's own caches are warmed; the others
still build theirs on their first request after a change (correct either way, only slower once).

**Measured** read-only on production data from a PC outside AWS (round trip to MySQL ~22 ms, to the
workflow database ~50 ms), OHP and Phodeo logins, filters Update, Other services, date range and
branch, page sizes 10 / 25 / 50, page 2, stats and filter options (76 calls):

| | Before | After |
|---|---|---|
| Calls over 800 ms | 22 of 76 | 3 of 76 (the two cold first loads after the caches were cleared, and the next call) |
| Filtered list (each filter and page size) | 527–1,143 ms | 235–720 ms (one 878 ms, the call right after the cold load) |
| Stats | 424–571 ms | 45–350 ms (mostly ~55 ms: the list's cached matches) |
| Filter options, first call / again | 821–928 ms / 484–722 ms | 526 ms / 41–47 ms |
| Cold first list (caches empty) | OHP 3,787 ms, Phodeo 1,650 ms | OHP 3,636 ms, Phodeo 1,528 ms: what the warm-up now does in the background |

Most of what's left per list call is round trips (2–3 per database) and ~250–300 ms of Python
(assignment, the page's lead details, also-in). On a server in the same AWS region as the databases
each round trip is ~1 ms instead of 22–50 ms.

---

## 29. WhatsApp templates and contacts (managed in the app)

Since 2026-12-08 who gets which WhatsApp alert is managed in the app, not in `.env`: one **template**
per alert type and one list of **contacts**. The code: `app/services/whatsapp_contacts.py`.

Each contact has an **owner** (since 2026-12-09 also Dhruva):

| Owner | `owner_key` | Gets |
|---|---|---|
| `koc` | `koc` | Every alert, with its toggles: about any vendor and about Dhruva |
| `dhruva` | `dhruva` | Only Dhruva's: the upload summary of Dhruva → KOC uploads / adds and the store visits of Dhruva → KOC leads (with its branch list). **Never** `vendor_lead` / `vendor_bulk`, and nothing about vendors |
| `vendor` | `vendor:<id>` | Only alerts about its own vendor (all four types) |

| Alert type | What | Has a branch |
|---|---|---|
| `upload_summary` | Vendor → KOC / Dhruva → KOC upload or single add (section 20) | No |
| `store_visit` | A shared lead's phone spun at a store (section 20) | Yes: the visit's branch |
| `vendor_lead` | One KOC → Vendors lead assigned to a vendor (section 25) | Spin leads: the lead's branch; others: no |
| `vendor_bulk` | Several at once: the summary (section 25) | As `vendor_lead`, per lead |

**An alert goes to a contact only when** all of these hold:

1. its **template is on** and has a KwikEngage template id (and `WHATSAPP_ALERTS_ENABLED=true`, the
   master switch);
2. the **contact is active**;
3. the contact's **toggle** for that alert type is on;
4. when the alert has a branch: the branch is one of the contact's **branches** (`all_branches`
   always matches; an alert without a branch goes to every contact, whatever its branches);
5. a **vendor contact**: the alert is **about its vendor**, and the vendor is **not paused**; a
   **Dhruva contact**: the alert is **about Dhruva** (upload summary or store visit), and Dhruva is
   **not paused**. KOC contacts get the alerts about every vendor and about Dhruva.

Order of the messages: the owner's contacts (the vendor's, or Dhruva's) first, then KOC's.

**Vendor paused** (`PUT /vendors/{id}/paused`): none of that vendor's contacts gets any alert; their
toggles are kept, and unpausing applies them again unchanged. KOC contacts still get the alerts about
that vendor. (It is the old per-vendor switch, same table and values: `crm_vendor_alert_settings`,
`alerts_enabled = 0` = paused.)

**Dhruva paused** (`PUT /dhruva/paused`): the same for the Dhruva contacts; KOC contacts still get
Dhruva's alerts. Kept in `crm_whatsapp_owner_settings` (one row, `owner_key = 'dhruva'`; no row = not
paused). A store visit nobody gets because the owner (vendor or Dhruva) is paused is recorded as
`vendor_off`.

**Templates** (`crm_whatsapp_templates`): at startup the app adds any missing row from `.env`
(`KWIKENGAGE_UPLOAD_SUMMARY_TEMPLATE_ID`, `KWIKENGAGE_VISIT_TEMPLATE_ID`, `KWIKENGAGE_VENDOR_LEAD_TEMPLATE_ID`,
`KWIKENGAGE_VENDOR_BULK_TEMPLATE_ID`, `KWIKENGAGE_TEMPLATE_LANGUAGE`): on when its id is set; the two
vendor ones also need `VENDOR_ASSIGNMENT_ALERTS_ENABLED=true`. So the first start behaves exactly as
before. From then on the rows count and `.env` changes are ignored (`.env` is only used while a row
is missing). Each message is sent in its template's language.

Admins: everything. View-only: the GETs. Vendor and Dhruva logins: 403. Every change applies at once
and is logged (`GET /log`, section 20) with before / after values. Prefix `/api/v1/whatsapp-alerts`.

| Method & path | What it does |
|---|---|
| `GET /templates` | The four, in the order above: `[{alert_type, label, template_id (null = none), language, enabled, ready (on and has an id), source (table, or env while its row is missing), parameters (the {{n}} the code fills, read-only), updated_by (null = seeded), updated_at}]` |
| `PATCH /templates/{alert_type}` | Body: any of `{template_id, language, enabled}`; only the fields sent change. **422** when it would be on without an id (turning on with none, or clearing the id of one that is on); 422 unknown alert type or field. Off = nothing queued for this alert (messages already queued are still sent; nothing is sent later). Logged (kind `template`): `paused` / `resumed` when only `enabled` changed, else `edited`; nothing changed = nothing logged |
| `POST /templates/{alert_type}/test` | Body `{contact_id}`. Sends this template with sample values **now** to the contact and returns the message (with KwikEngage's answer). Works while the template is off, the contact paused or `WHATSAPP_ALERTS_ENABLED=false`. 400 if the API key or the template id is missing; 404 unknown contact. Logged (kind `contact`, action `test`, with the result) |
| `GET /contacts` | `?owner=koc\|dhruva\|vendor&vendor_id=&koc=true\|false&active=true\|false` (`koc=true`: KOC contacts only, not Dhruva's; `koc=false`: vendor contacts). KOC contacts first, then Dhruva's, then by vendor; each by name: `[{id, name, phone (E.164), owner (koc / dhruva / vendor), vendor_id (vendor contacts only), vendor_name, all_branches, branch_ids (Branches page ids, [] when all), is_active, alerts: {upload_summary, store_visit, vendor_lead, vendor_bulk}, created_at, updated_at}]` |
| `POST /contacts` | Body `{name, phone, owner?, vendor_id?, all_branches? (true), branch_ids?, is_active? (true), alerts?}`. `owner`: `koc`, `dhruva` or `vendor` (with `vendor_id`); not sent: `vendor` when `vendor_id` is set, else `koc`. Any Indian phone format or `+<country code>…`. Toggles not sent: KOC and Dhruva contacts get `upload_summary` + `store_visit` on, a vendor contact all four. 201; 422 bad number, unknown vendor, a vendor contact without `vendor_id` or a KOC / Dhruva one with it, a Dhruva contact with `vendor_lead` / `vendor_bulk` on, unknown branch or no branch when not all branches; **409** its owner (KOC, Dhruva, or that vendor) already has the number (different owners may share one). Logged (`added`) |
| `PATCH /contacts/{id}` | Body: any of `{name, phone, owner, vendor_id, all_branches, branch_ids, is_active, alerts}`; only the fields sent change (in `alerts`, only the toggles sent). Moving it: `owner` (`vendor` with a `vendor_id`), or `vendor_id` alone (a vendor's id = that vendor's contact, null = a KOC contact); moved to Dhruva, its `vendor_lead` / `vendor_bulk` toggles are turned off. 422 a vendor toggle on for a Dhruva contact. `is_active: false` = paused: kept, gets nothing. 409 as above. Logged with before / after: `paused` / `resumed` when only `is_active` changed, else `edited`; nothing changed = nothing logged |
| `DELETE /contacts/{id}` | 204. Messages already queued for it are still sent. Logged (`removed`, with the old values) |
| `POST /contacts/{id}/test` | Body `{template: "upload_summary" \| "store_visit" \| "vendor_lead" \| "vendor_bulk"}` (default `upload_summary`). As `POST /templates/{alert_type}/test`. A Dhruva contact: `Dhruva` as {{1}}; the vendor templates give 422 (also through `/templates/{alert_type}/test`) |
| `GET /vendors` | Every vendor (active first, then by name): `[{vendor_id, vendor_name, vendor_active, paused, contacts, active_contacts}]` |
| `PUT /vendors/{vendor_id}/paused` | Body `{paused}`. Logged (kind `vendor_paused`, `paused` / `unpaused`, before / after `{paused}`) when it changes. 404 unknown vendor |
| `GET /dhruva` | `{paused, contacts, active_contacts}` |
| `PUT /dhruva/paused` | Body `{paused}`. Logged (kind `dhruva_paused`, `paused` / `unpaused`, before / after `{paused}`) when it changes |

Change log `before` / `after` of a contact: `{id, name, phone, owner, vendor_id, all_branches, branch_ids,
is_active, alerts}` (rows before 2026-12-09 have no `owner`); of a template: `{alert_type, template_id, language, enabled}`; a test's `after`
adds `template, message_id, status, error`.

**Removed** (the frontend moves to the paths above in the same release): `GET/POST /recipients`,
`PATCH/DELETE /recipients/{id}`, `POST /test`, `GET/POST /vendors/{id}/numbers`,
`PATCH/DELETE /vendor-numbers/{id}`, `POST /vendor-numbers/{id}/test`, `PUT /vendors/{id}/alerts`
(→ `PUT /vendors/{id}/paused`, with the opposite meaning: `{paused: true}` = the old `{enabled: false}`).
`GET /vendors` now returns `paused` and contact counts instead of `alerts_enabled` and `numbers`.
`/status` returns `templates` and contact counts instead of the template ids and `active_recipients` /
`active_vendor_numbers` / `vendors_alerts_off`.

**Migration** `migrations/2026-12-08_whatsapp_contacts_templates.sql`: run it **after** the three
earlier WhatsApp migrations (`2026-12-04_vendor_whatsapp.sql`, `2026-12-07_vendor_lead_alerts_fix.sql`,
`2026-12-04_store_visit_alerts.sql`) and **before** deploying the new code. It creates the two tables
and copies today's numbers, so every alert goes to exactly the same numbers as before:

| From | To | Toggles |
|---|---|---|
| Admin numbers (`crm_whatsapp_recipients`) | KOC contacts | `upload_summary`, `store_visit` on; `vendor_lead`, `vendor_bulk` off |
| Vendor numbers (`crm_vendor_whatsapp_numbers`) | That vendor's contacts | All four on (only ever about their own vendor) |

All branches, active / paused as before, the original `created_at`, and `legacy_table` / `legacy_id`
(the old row) on each. The vendors' switches need no move: they are the paused flag. Safe to run
twice (a row already copied, or a number its owner already has, is skipped); its last step checks that
no number is missing. The old tables are kept, unchanged, no longer read. Until the migration has run
the new code has no contacts, so **nobody gets any alert**: the server logs an ERROR at startup and
`/status` shows `contacts_not_moved: true`. Rollback (before anything was changed in the app): drop
the two new tables and deploy the previous code.

**Dhruva owner migration** `migrations/2026-12-09_whatsapp_dhruva_owner.sql` (after the 2026-12-08 one):
creates `crm_whatsapp_owner_settings` (Dhruva's paused flag) if missing; the app also creates it at
startup. No column or row changes: `owner_key` already takes `dhruva`, and the unique key
`(owner_key, phone_e164)` keeps a number once per owner. Messages to Dhruva contacts have
`recipient_type` `dhruva` (message log filter `recipient_type=dhruva`).
