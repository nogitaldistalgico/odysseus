# Fork-Erweiterungen

Dieser Fork folgt `upstream/dev` und ergänzt einige Funktionen. Hier steht, was sie tun und wo sie im Code sitzen. Die Fork-Tests liegen in eigenen Dateien unter `tests/`.

## Durchreich-Modus (Passthrough)

Für Assistenten, die ihren Kontext selbst verwalten. Chats mit einem Modell, das auf ein Muster aus dem Setting `passthrough_model_patterns` passt (Glob, Standard `absoluter-agent*`), gehen unverändert an das Modell:

- nur die User- und Assistant-Züge: kein Preface (Gedächtnis, RAG, Websuche, Skills, Notizen), keine Datumszeile, keine Kompaktierung, kein Agent-Modus, kein Research, kein Fitness-Coach-Prompt
- keine Hintergrundaufgaben (Titel, Gedächtnis, Zusammenfassungen) auf diesem Modell
- jede Anfrage trägt die Chat-ID im Header `X-Odysseus-Chat`
- `/compact` lehnt solche Chats ab, „Umschreiben“ nutzt das Hintergrund-Modell
- Anhänge werden nicht verarbeitet. Je Anhang kommt eine Zeile an den Text:
  `[Anhang: <name> | id=<upload-id> | mime=<mime> | bytes=<größe>]`
  Der Name ist der gesäuberte Upload-Name. Das Modell holt die Datei selbst über `GET /api/upload/{id}` (Besitzer geprüft).

Code: `src/passthrough.py` (`is_passthrough_model` ist die einzige Entscheidungsstelle, gespiegelt in `static/js/passthrough.js`), Aufrufe in `routes/chat_routes.py`, `routes/chat_helpers.py`, `src/chat_handler.py`, `src/context_compactor.py`, `src/task_endpoint.py`, `routes/session_routes.py`, `routes/history/history_routes.py`. Tests: `tests/test_passthrough_*.py`.

Jede Anfrage geht genau einmal an das Modell: keine automatische Wiederholung, keine Antwort aus dem Cache, kein Wechsel auf ein anderes Modell und kein Kürzen des Verlaufs.

Wer neue Kontext-Einspeisungen, Eskalationen oder Modell-Fallbacks einbaut, prüft sie gegen `is_passthrough_model`.

## Chat-Endpunkte: 409 statt stillem Wechsel

Eine Chat-Nachricht läuft nie still über einen anderen Modell-Endpunkt als den gewählten. `POST /api/chat` und `POST /api/chat_stream` antworten mit 409, bevor der Stream beginnt. Die Bindung des Chats bleibt dabei unverändert:

```json
{"detail": {"code": "endpoint_unknown", "message": "...", "endpoint_id": "<id>"}}
```

| `code` | Wann |
|---|---|
| `endpoint_unknown` | Die `selected_endpoint_id` gibt es nicht, oder sie gehört einem anderen Konto. Das gilt auch für Administratoren. |
| `endpoint_disabled` | Der gewählte Endpunkt ist ausgeschaltet. |
| `endpoint_ambiguous` | Der Chat hat keine Bindung und keine eigenen Zugangsdaten, die Anfrage nennt keine ID, und mehrere Endpunkte passen zur Adresse. `endpoint_id` ist dann `null`. |

- Clients werten `detail.code` aus, nicht den Text. Die Nachricht gilt als nicht gesendet.
- `chat_stream` liest `selected_model`, `selected_endpoint_id` und `selected_endpoint_url` aus dem Formular oder aus dem JSON-Body.
- Scheitert die Prüfung selbst, etwa an der Datenbank, läuft die Nachricht weiter, und im Log steht „Endpoint route guard skipped“.
- `POST /api/research/start` ist nicht betroffen. Eine unbekannte, fremde oder ausgeschaltete `endpoint_id` ergibt dort 404.

Code: `routes/endpoint_route_guard.py`, Aufrufe in `routes/chat_routes.py`. Tests: `tests/test_endpoint_route_guard.py`.

## Film-Chat live: `/api/film/*`

Ein Assistent hinter einem Durchreich-Modell kann neben `/v1` eine kleine `/film`-API anbieten: einen Ereignisstrom je Chat und ein paar Aufrufe dazu. Odysseus reicht genau diese Aufrufe weiter, alles andere ergibt 404 oder 405:

| Aufruf | Zweck |
|---|---|
| `GET /api/film/event?chat=<id>` | Ereignisstrom (SSE), ungepuffert und ohne Lesezeitlimit |
| `GET /api/film/session/status` | Welche Chats gerade arbeiten |
| `GET /api/film/session/<id>/message` | Die laufende Runde |
| `POST /api/film/session/<id>/prompt_async`, `…/abort` | Nachricht senden, anhalten |
| `GET` und `POST /api/film/session/<id>/board` | Storyboard lesen und ändern |

- **Der Endpunkt hängt nur am angemeldeten Konto**, nie am Chat oder an einer Angabe des Clients. Es zählen eingeschaltete Endpunkte mit einem Durchreich-Modell, die dem Konto selbst gehören. Gemeinsame Endpunkte ohne Besitzer zählen nicht, denn der Assistent erkennt die Person allein am Schlüssel.
- Ohne eigenen Endpunkt kommt 404. Mehrere eigene mit verschiedener Adresse oder verschiedenem Schlüssel ergeben 503.
- 401 und 403 des Assistenten werden zu 502, damit ein Client sie nicht für eine abgelaufene Anmeldung hält. Ist er nicht erreichbar, kommt 503. Andere Fehler, auch 404 und 409, bleiben.
- Bearer-Tokens brauchen das Recht `chat`.
- Geht der Client, schließt Odysseus auch den Strom zum Assistenten.

Code: `routes/film_routes.py`, `services/film_proxy.py`. Tests: `tests/test_film_relay.py`.

`POST /api/session/<id>/message` nennt in der Antwort zusätzlich die Kennung der gespeicherten Nachricht: `{"status": "ok", "id": "<id>"}`. Wurde der Chat inzwischen gelöscht, fehlt `id`. Tests: `tests/test_add_message_id.py`.

## API-Tokens für Companion-Clients

- Kalender, Notizen, Tasks und Research akzeptieren Bearer-Tokens und arbeiten im Namen des Token-Besitzers (`require_user_api_aware` in `src/auth_helpers.py`). Upstream lässt dort keine Tokens zu.
- Chat, Sitzungen, Uploads, Kalender, Notizen, Tasks und Research brauchen das Token-Recht `chat`, E-Mail braucht `email:read`, `email:draft` oder `email:send` (wie Upstream).
- Einen vom Agenten vorbereiteten E-Mail-Entwurf gibt ein Token nur frei, wenn es `agent:privileged` und `email:send` hat (`require_email_approval` in `routes/email/email_helpers.py`). Upstream erlaubt das nur im Browser.
- Notizen: Der Browser muss beim Speichern und Abhaken `body_revision` oder `base_updated_at` mitschicken, sonst antwortet der Server mit 409. Für Bearer-Tokens ist die Angabe freiwillig. Der ersetzte Stand bleibt dann immer als Version erhalten. Eine veraltete Angabe ergibt auch dort 409. Wer eine Notiz mitbenutzt, verwaltet nur der Browser. Tests: `tests/test_companion_client_contracts.py`.
- Tasks mit Shell- oder SSH-Aktionen legt ein Token nur mit `agent:privileged` an oder startet sie.
- Token-Scope `agent:privileged`: hebt für diesen Token die Agent-Tool-Grenze und die Sperre beim Fortsetzen nach Tool-Freigaben auf (`is_delegated_agent_credential`). Gesetzt wird er pro Token im Admin-Panel.

## Spracheingabe: Audioformat

`POST /api/stt/transcribe` reicht das Format der Aufnahme an den Transkriptions-Endpunkt weiter. Der Content-Type des Uploads bestimmt die Endung, ersatzweise die Endung des Dateinamens, sonst gilt WebM. Weitergegeben wird nur ein neutraler Name wie `audio.m4a`, nie der Dateiname des Clients. Code: `stt_upload_part` in `services/stt/stt_service.py`. Tests: `tests/test_stt_upload_format.py`.

## Chat-Widgets

Modelle können interaktive Widgets als ```` ```widget ````-Fence ausgeben. Gerendert wird in einer Sandbox-Frame-Seite mit eigener CSP (`static/widget-frame.html`, `WIDGET_FRAME_CSP` in `core/middleware.py`), nicht per srcdoc. Der Prompt wird nur eingespeist, wenn der Client `widgets=true` sendet. Die Basis-Styles in `static/js/widgetDocument.js` bilden auch die `--ody-*`-Variablen des Companion-Formats ab. Code: `static/js/widgets.js`, `static/js/widgetDocument.js`, `src/widget_prompt.py`, `static/css/widgets.css`.

## Chat: Ganzer Text einer Bestellung

Steht ein ```` ```bestelltext ````-Block direkt unter einem ```` ```antworten ````- und einem ```` ```text ````-Block, zeigt der Chat ihn zugeklappt („Show full text“), aufgeklappt vollständig. Überall sonst ist er ein normaler Codeblock. Die gespeicherte Nachricht bleibt unverändert. Während des Streamens steht der Block noch offen. Code: `foldsAway` in `static/js/markdown.js`. Tests: `tests/test_chat_order_text_js.py`.

## Media Studio: lokale Modelle

Lokale Bild- und Video-Endpunkte (ModelEndpoint `model_type` „image“) erscheinen als `local/<endpoint_id>/<model>`. Die Fähigkeiten kommen von `GET /models` bzw. `/videos/models` des Endpunkts. Lokale Fotos laufen als Hintergrund-Jobs (`job_status` „pending“, Abfrage über `/api/studio/jobs/{id}`), Videos über `<base>/videos`. Code: `routes/studio/studio_routes.py`, `routes/studio/studio_helpers.py`.

## Media Studio: Auftragskennung, Bild-Jobs und Kosten

Alle Felder sind freiwillig. Ohne sie antworten die Routen wie zuvor. Code: `routes/studio/studio_requests.py`, Tabelle `studio_requests`.

- **`client_request_id`** (8 bis 100 Zeichen `[A-Za-z0-9_-]`) bei `generate/photo`, `generate/video`, `extend-video` und `edit-video`: Der Auftrag wird gespeichert, bevor die Anfrage an den Anbieter geht, und läuft weiter, wenn der Client die Verbindung verliert. Jede Wiederholung liefert denselben Auftrag (Header `X-Studio-Replayed: 1`) und kostet nichts. Anderer Inhalt unter derselben Kennung ergibt 409. Kennungen gelten je Besitzer und bleiben erhalten, auch wenn das Medium gelöscht ist.
- **`GET /api/studio/requests/{client_request_id}`**: Stand eines Auftrags. 404 heißt, er kam nie an. Dann mit derselben Kennung erneut senden.
- **`outcome`** (`ok`, `rejected`, `blocked`, `unknown`, `null` solange er läuft), **`error_code`** und **`retryable`** an Aufträgen und Medien. Bei `unknown` wurde die Anfrage abgeschickt und möglicherweise berechnet. Der Server wiederholt eine abgeschickte Anfrage nie selbst. Nur wenn gar keine Verbindung zustande kam, versucht er es nach 1 und nach 3 Sekunden noch einmal und schreibt die Ursache je Adresse ins Log.
- **`wait: false`** bei `generate/photo`: sofortige Antwort mit `job_status` „pending“, Abfrage über `/api/studio/jobs/{id}`.
- **`max_cost_usd`**: Geprüft wird die fertige Anfrage kurz vor dem Absenden. Was sie offen lässt (Länge, Auflösung, Ton), zählt mit dem höchsten veröffentlichten Preis. Liegt der Betrag darüber oder ist er unbekannt, kommt 422, und die Kennung bleibt frei. `estimated_cost_usd` am Medium nennt diesen Höchstbetrag.
- **`estimate-cost`** schätzt auch Bilder, mit den Preisen aus `/api/v1/images/models/{id}/endpoints`. Lässt der veröffentlichte Preis etwas offen, ist `usd` `null`, `basis` nennt den Grund und `usd_range` die Spanne. `cost_usd` am Medium steht nur dort, wenn der Anbieter die Kosten gemeldet hat.
- **`max_usd`** steht in jeder Antwort von `estimate-cost`: der Betrag, gegen den die Bestellung `max_cost_usd` prüft. `usd` bleibt der wahrscheinliche Preis. Bei neuen Videos liegt `max_usd` oft höher, etwa wenn Ton, Auflösung oder Dauer offen sind oder das Modell die gewünschte Dauer nicht anbietet. `null` heißt: Der Höchstpreis ist unbekannt, jede Bestellung mit `max_cost_usd` ergibt 422. Der Betrag gilt für dieselben Angaben wie in der Bestellung. `reference_image_count` zählt dabei jedes mitgeschickte Bild, auch Anfangs- und Endbild und Charakterbilder (Bilder aus `base_media_id` gehen doppelt raus und zählen doppelt).
- **`resolution`, `aspect_ratio`, `background`, `quality`, `output_format`** gehen bei OpenRouter-Bildern nur raus, wenn der Client sie ausdrücklich schickt und das Modell sie führt. Der Rest steht in `ignored_parameters`. `reference_quality: "original"` schickt Vorlagen unverkleinert.
- `source_media_ids` nennt bei Bildern, Videos, Filmen, Einzelbildern und Teilbildern alle direkten Vorlagen aus dem Studio, bei verlängerten und geänderten Videos die Vorlage zuerst. Tonspuren, Charakterbilder und Uploads stehen nicht darin. Bei Medien von vor dem 29.12.2026 kann das Feld fehlen. `source_media_id` ist das ältere Einzelfeld, bei neu erzeugten Videos bleibt es leer.
- API-Tokens brauchen für alle Studio-Routen das Recht `chat`.

`hidden: true` bei `generate/photo` hält Zwischenschritte aus der Bibliothek heraus. Sonst verhält sich das Bild wie jedes andere, `PATCH /api/studio/media/{id}` mit `hidden: false` nimmt es auf.

Tests: `tests/test_studio_paid_requests.py`.

## Media Studio: Bildbearbeitung direkt bei Google

`POST /api/studio/image-ops` nutzt `gemini-nano-banana-3` direkt über die Gemini-API für das, was OpenRouter nicht anbietet: Bereich unter einer Maske ändern (`inpaint`), hochskalieren (`upscale`, 2K bis 8K), freistellen (`cutout`), in 3 bis 6 Ebenen zerlegen (`layers`), in SVG umwandeln (`vectorize`), mit Google-Suche erzeugen (`generate`). Immer ein Job, `client_request_id` ist Pflicht. Code: `routes/studio/studio_image_ops.py` (Ablauf), `routes/studio/studio_google.py` (Format, Grenzen, Kosten).

- Schlüssel: `ODYSSEUS_STUDIO_GOOGLE_API_KEY` in der `.env`, mit Bezahlung. Gemini-Endpunkte unter Settings -> Models zählen hier nicht: Mit einem bezahlten Schlüssel dort ließe sich auch chatten, und das deckt die Monatsgrenze nicht ab. Ohne Schlüssel meldet `GET /api/studio/image-ops` `available: false`.
- Maske: PNG, weiß wird geändert, gleiches Seitenverhältnis wie die Vorlage. Außerhalb der Maske bleibt jedes Pixel erhalten (`keep_unmasked`).
- Ebenen und SVG sind eigene Medien, stehen in `outputs` am Hauptbild und nicht in der Bibliothek. Das Hauptbild zeigt alle Ebenen übereinander bzw. die Vorschau des SVG. SVG-Dateien gibt es nur als Download mit gesperrten Skripten.
- Jede Ebene in `outputs` hat eine kleine Vorschau mit Transparenz (`preview_url`, WebP, höchstens 1024 px), ihre Maße und in `bbox` den Rahmen des Sichtbaren (`[x, y, Breite, Höhe]` in Anteilen von 0 bis 1). Bei älteren Ergebnissen fehlen diese Felder.
- `layers` ohne `layer_count` lässt das Modell entscheiden (3 bis 6 mit Hintergrund, geschätzt wird mit 6). `layer_names` nennt 2 bis 5 Teile von hinten nach vorn, ohne den Hintergrund. Kommen genau so viele zurück, stehen die Namen als `name` in `outputs`.
- Google malt den Hintergrund neu und lässt dabei manchmal etwas weg. Wo keine Ebene liegt, setzt der Server deshalb die Originalpixel ein, darunter wird Googles Bild farblich angeglichen (`repair_background`). Liegen Ebenen und Vorlage nicht aufeinander, bleibt alles, wie es kam.
- `generate` erzeugt ein neues Bild und lässt das Modell vorher bei Google nachschlagen. `search` ist Pflicht: `"web"` für Fakten, `"image"` für Bilder als Sehvorlage, oder beides. Freiwillig: `reference_ids` (bis 14), `aspect_ratio`, `image_size` (Standard 1K), `hidden`. Bilder echter Menschen findet Googles Bildersuche nicht.
- Das fertige Bild trägt dann `search` mit `queries`, `sources` (`kind`, `title`, `url` der Webseite) und `suggestions_html`, sonst `null`. Googles Bedingungen verlangen, die Suchvorschläge unverändert und die Quellen als direkte Links beim Bild zu zeigen. `suggestions_html` ist fremdes HTML und gehört in einen abgeschotteten Rahmen ohne Skripte (`searchSection` in `static/js/studio/payload.js`). Bei Suchen speichert Google Prompt, Vorlagen und Ergebnis 30 Tage.
- Google berechnet jede einzelne Suche (5.000 im Monat frei, danach 14 $ je 1.000) und bietet keine Begrenzung. Die Schätzung enthält 5 Suchen, `cost_usd` nur die Token.
- `cutout` stellt mit `object_names` (2 bis 6 Namen) oder `mask_id` mehrere Objekte auf einmal frei. In der Maske ist jede zusammenhängende weiße Fläche ein Objekt (höchstens 6, winzige Flecken zählen nicht), der Server zeichnet daraus nummerierte rote Rahmen auf eine Kopie. Ab zwei Objekten stehen sie einzeln mit `role: "object"` in `outputs`, das Hauptbild zeigt alle zusammen. Google hält die Anzahl nicht immer ein. `max_cutout_objects` in `GET /api/studio/image-ops` zeigt, dass der Server das kann. Preis vorab: `estimate-cost` mit `object_count`.
- Vorlagen gehen in voller Größe raus. Was Google ablehnen oder umsonst berechnen würde, wird vorher mit 422 abgewiesen.
- Monatsgrenze für alle Konten zusammen, gemeinsam für Bilder und Musik: `ODYSSEUS_STUDIO_GOOGLE_MONTHLY_LIMIT_USD`, Standard 10, 0 schaltet ab. Laufende und möglicherweise berechnete Aufträge zählen mit. `GET /api/studio/image-ops` zeigt Verfügbarkeit, Grenze und Verbrauch.
- Preis vorab: `estimate-cost` mit `operation`.

Tests: `tests/test_studio_google.py`, `tests/test_studio_image_ops.py`, `tests/test_studio_search.py`, `tests/test_studio_objects.py`.

## Media Studio: Ebenen zusammensetzen

`POST /api/studio/compose` legt vorhandene Bilder übereinander, etwa nachdem eine einzelne Ebene geändert wurde. Läuft mit Pillow auf dem Server, ohne Modell, ohne Schlüssel und ohne Kosten. Code: `routes/studio/studio_compose.py`.

- `layers`: 2 bis 12 eigene Studio-Bilder von hinten nach vorn, das erste ist der Hintergrund. Teile einer Zerlegung und Bilder mit `hidden` zählen mit. Freiwillig: `client_request_id` und `hidden`.
- Ergebnis ist ein PNG in der Größe des Hintergrunds, als Job mit Abfrage über `/api/studio/jobs/{id}`. `source_media_ids` nennt die Ebenen in der bestellten Reihenfolge.
- Sofort abgelehnt werden fremde oder fehlende Kennungen (404), alles außer fertigen Bildern und Ebenen, deren Seitenverhältnis mehr als 2 % vom Hintergrund abweicht (422). Eine Ebene ohne jede Transparenz würde alles darunter verdecken: Der Job endet mit `invalid_request`.

Tests: `tests/test_studio_compose.py`.

## Media Studio: Eigene Bilder übernehmen

`POST /api/studio/import` macht aus einem eigenen Upload (`upload_id`) ein gewöhnliches Studio-Bild mit `generation_mode: "upload"`, etwa als Startbild für ein Video. `client_request_id` ist Pflicht, `hidden` freiwillig. Die Antwort ist sofort fertig, die Datei bleibt unverändert, Kosten entstehen nicht. PNG, JPEG und WebP bis 67 Megapixel. Fremde oder fehlende Uploads ergeben 404, alles andere 422. `image_import` in `GET /api/studio/image-ops` zeigt, dass es den Aufruf gibt. Code: `routes/studio/studio_import.py`. Tests: `tests/test_studio_import.py`.

## Media Studio: Stimme eines Charakters

Ein Charakter kann eine kurze Aufnahme bekommen, deren Klang manche Videomodelle nachahmen. Code: `routes/studio/studio_voices.py`.

- `PUT /api/studio/characters/{id}/voice` (multipart `file`, WAV, MP3 oder M4A bis 15 MB, 3 bis 15 s), `GET` zum Anhören, `DELETE` zum Löschen. `PATCH /api/studio/characters/{id}` mit `voice_enabled` schaltet sie ein und aus. Alles nur für den Besitzer. Der Server wandelt in WAV um und entfernt dabei Metadaten.
- `GET /api/studio/characters` nennt `has_voice`, `voice_enabled` und `voice_seconds`.
- `generate/video` mit `voice_character_ids` schickt genau diese Aufnahmen in dieser Reihenfolge mit, höchstens 5 und zusammen 15 s. Jeder Eintrag muss auch in `character_ids` stehen. Wer nur zu sehen ist, bleibt weg. Leer oder weggelassen geht keine Stimme mit. Wer was sagt, gehört in den Prompt. Am Ergebnis nennt `voice_character_ids`, wessen Stimme mitging.
- `supports_voice_references` steht je Videomodell in `/api/studio/models`, bisher nur bei Wan 3.0. Der Katalog nennt bei mehr Modellen Ton als Eingabe, unterscheidet aber nicht, wozu.
- 422 statt eines bezahlten Videos ohne die bestellte Stimme: bei anderen Modellen, mit erstem oder letztem Bild (OpenRouter lässt dann die Vorlagen weg), bei Charakteren ohne eingeschaltete Stimme oder außerhalb von `character_ids` und bei `generate_audio: false`.
- OpenRouter nimmt Aufnahmen nur über eine öffentliche Adresse. Die Kopie liegt dafür unter einem zufälligen Namen im S3-Speicher, der signierte Link gilt 30 Minuten. Gelöscht wird sie, sobald der Auftrag fertig oder gescheitert ist, sonst räumt der Hintergrundlauf sie nach Ablauf des Links weg.

Tests: `tests/test_studio_voices.py`. Einer davon braucht ein installiertes ffmpeg.

## Media Studio: Angaben zu den Modellen

Fähigkeiten, erlaubte Werte, Grenzen und Preise kommen aus dem Katalog von OpenRouter (`/videos/models`, `/images/models`, `/images/models/{id}/endpoints`, `/models`), auch die Preise für den direkten Google-Weg. Neue Felder des Katalogs stehen über `video_constraints` in `routes/studio/studio_preprocess.py` sofort zur Verfügung.

Fest im Code steht nur, was der Katalog nicht hergibt: die Regeln in `_PROSE` (`routes/studio/studio_video_edit.py`) und die Token je Bildgröße (`IMAGE_TOKENS` in `routes/studio/studio_pricing.py`), beide mit Quelle. Veröffentlicht OpenRouter eine Höchstlänge für Eingangsvideos, geht sie vor.

## Media Studio: Videos bearbeiten und verlängern

`POST /api/studio/edit-video` arbeitet mit jedem Modell, das bei OpenRouter `edit` in `supported_tasks` führt, dazu mit den älteren Modellen ohne diese Angabe. Code: `routes/studio/studio_video_edit.py`.

- Ist OpenRouter nicht erreichbar, liefert `/api/studio/models` die letzte gute Liste, auch nach einem Neustart (`studio_models.json` im Datenordner). Gab es noch keine, kommt eine Ersatzliste mit je einem Modell und `"fallback": true`. Clients sollten sie nicht aufheben, sondern nach gut einer Minute neu fragen.
- Freiwillig: `duration`, `resolution`, `aspect_ratio`, `generate_audio`. Ohne Angabe behält das Ergebnis, was die Vorlage hat. Was ein Modell nicht annimmt, steht in `ignored_parameters`.
- Regeln der Anbieter sind eingebaut: Gemini Omni bekommt immer eine Dauer, xAI nie eine Einstellung, Muse eine auf 24 Bilder pro Sekunde und feste Maße umgerechnete Kopie. Zu lange Vorlagen werden vor dem Bezahlen abgewiesen.
- Preis vorab: `estimate-cost` mit `operation: "edit_video"`, `source_video_id` und den Einstellungen.
- `supported_tasks` steht je Videomodell in `/api/studio/models`.
- `extend-video` mit `use_real_continuation` schickt Modellen, die `extend` in `supported_tasks` führen, diese Aufgabe samt Dauer. Enthält das Ergebnis die Vorlage schon, wird sie nicht noch einmal davorgesetzt. Eine Dauer, die das Modell nicht anbietet, ergibt 422. Preis vorab: `operation: "extend_video"`.

Tests: `tests/test_studio_video_edit.py`.

### Kopie der Vorlage im Speicher

Bearbeiten, Verlängern und Hochrechnen geben dem Anbieter die Vorlage als Link auf eine Kopie im S3-Speicher, je Auftrag eine unter `studio_exports/<zufällig>`. Code: `routes/studio/studio_exports.py`.

- Gelöscht wird sie, wenn der Auftrag fertig, gescheitert oder abgelehnt ist.
- Ist offen, ob der Auftrag angekommen ist (Zeitüberschreitung, 500), bleibt sie. Solche und nach einem Neustart oder Speicherausfall liegen gebliebene Kopien räumt die Hintergrundschleife weg, sobald sie 90 Minuten alt sind (der Link gilt 30).
- Bricht die Anfrage während des Hochladens ab, wird die Kopie gelöscht, sobald das Hochladen zu Ende ist.
- Kopien aus der Zeit davor heißen `studio_export_…` und werden nicht angefasst. `python scripts/list_studio_exports.py` listet sie auf und löscht nichts.
- Das fertige Video wird als `<Datei>.delivered` geladen und bleibt so, bis der Auftrag abgeschlossen ist. Wird die Nachbearbeitung unterbrochen, beginnt sie damit von vorn, auch wenn der Link des Anbieters abgelaufen ist. Gelingt sie 48 Stunden nach der Lieferung noch nicht, gilt der Auftrag als fertig, das Video bleibt, wie es geliefert wurde, und `error` nennt es. Übrige `.delivered`-Dateien und halbfertige Umwandlungen räumt die Hintergrundschleife weg.
- `GET /api/studio/jobs/{id}` wartet höchstens 8 Sekunden. Dauert die Nachbearbeitung länger, läuft sie im Hintergrund weiter und die Antwort bleibt `pending`. Umgewandelt wird immer nur ein Video zur gleichen Zeit.
- Scheitert ein Versuch, das Video fertigzustellen, steht der Grund in `error`, solange der Auftrag `pending` ist. Beim fertigen Video steht dort nur noch, was am Ergebnis nicht geklappt hat, sonst `null`.

Tests: `tests/test_studio_exports.py`.

## Media Studio: Videos hochrechnen

`POST /api/studio/upscale-video` rechnet ein eigenes Video (auch einen geschnittenen Film) mit `black-forest-labs/flux-video-upscale` über OpenRouter hoch. Felder: `source_video_id`, `resolution` (`"1080p"`, `"2K"` oder `"4K"`, kurze Seite 1080, 1440 oder 2160), dazu `client_request_id`, `max_cost_usd`, `hidden`. Weg und Abfrage wie bei `edit-video`. Code: `routes/studio/studio_upscale.py`.

- Mit 422 und ohne Kosten abgelehnt: Vorlage schon so groß, mehr als 3-fach, länger als `max_seconds` (300, solange OpenRouter keine Grenze nennt), nicht lesbar, Ergebnis zu groß für die Fotos-App (mehr als 36.864 Makroblöcke, etwa Breitbild 21:9 in 4K, oder 4K mit mehr als rund 60 Bildern pro Sekunde).
- Kommt das Ergebnis ohne Ton oder mit stummer Tonspur (unter -60 dB, die Vorlage darüber), legt das Studio den Ton der Vorlage darunter. Was die Fotos-App nicht nimmt, wird umgewandelt. Scheitert etwas davon, bleibt das bezahlte Video erhalten und `error` nennt es.
- Preis vorab: `estimate-cost` mit `operation: "upscale_video"`, `source_video_id`, `resolution` (Bildpunkte des Ergebnisses mal aufgerundete Sekunden mal Katalogpreis; es zählt das Längere aus Bild und Datei).
- `video_upscale` in `/api/studio/models` sagt, dass der Server es kann. Nötig sind ffmpeg, OpenRouter-Schlüssel und der S3-Speicher.
- Die Doku von OpenRouter (gelesen am 29.12.2026) nennt weder Höchstlänge noch Ton oder Format des Ergebnisses. Ein echter Auftrag am 30.12.2026 lief samt Ton durch; die Grenzen sind nicht ausgemessen.

Tests: `tests/test_studio_upscale.py`.

## Media Studio: Clips verbinden und Einzelbilder

Beides läuft mit ffmpeg auf dem Server und kostet nichts. Code: `routes/studio/studio_clips.py`.

- `POST /api/studio/concat`: bis zu 30 eigene Videos in einer Reihenfolge, das erste gibt Bildgröße und Bildrate vor. `audio_id` legt eine eigene Tonspur darunter (`audio_volume`, `audio_fade_out`), `clip_volume` regelt den Ton der Clips. Läuft als Job, Abfrage über `/api/studio/jobs/{id}`.
- `concat` mit `tracks` statt der `audio_*`-Felder mischt mehrere Tonspuren: beliebig viele Stimmen (`role: "voice"`, Beginn = `clip_index` plus `offset` Sekunden) und höchstens eine Musik (`role: "music"`). Stimmen überlappen nie, die nächste wartet. Reicht der Film nicht, bleibt das letzte Bild bis zum Satzende stehen. `duck` (Standard 0,3) senkt die Musik, solange jemand spricht. `GET /api/studio/audio` meldet mit `mix: true`, dass der Server das kann.
- `POST /api/studio/frames`: Einzelbilder an bis zu 24 Zeitmarken (`times`) oder gleichmäßig verteilt (`count`). Die Bilder sind eigene Medien außerhalb der Bibliothek, derselbe Zeitpunkt wird nur einmal erzeugt.
- ffmpeg öffnet nur echte Mediencontainer von der Platte, keine Playlists und keine Netzadressen.

Tests: `tests/test_studio_clips.py`. Fünf davon brauchen ein installiertes ffmpeg.

## Media Studio: Gesprochener Text

`POST /api/studio/audio` mit `operation: "speech"`, `model`, `text` (bis 2000 Zeichen) und `voice` lässt einen Text über OpenRouter vorlesen. Immer ein Job, `client_request_id` ist Pflicht. Code: `routes/studio/studio_audio.py`.

- Ergebnis ist ein Medium mit `media_type: "audio"` als MP3 mit `duration`. In `GET /api/studio/library` steht es nur mit `include_audio=1`.
- `GET /api/studio/audio` nennt die Modelle mit Stimmen, Sprachen, Höchstlänge und Preis je 1000 Zeichen. Modelle, die nach Token oder Sekunden abrechnen, haben dort keinen Preis. Modelle, die nur Rohdaten (`pcm`) liefern, fehlen.
- Die Sprache ergibt sich aus Text oder Stimme. `language` wird nicht gesendet und steht in `ignored_parameters`.
- `cost_usd` ist aus Zeichen und Preis gerechnet (`cost_basis: "computed"`), weil der Anbieter nur den Ton zurückgibt. Preis vorab: `estimate-cost` mit `operation: "speech"`, Text in `prompt`.
- `operation: "music"` ist vorgesehen, aber noch nicht gebaut (`not_configured`).

Tests: `tests/test_studio_audio.py`. Vier davon brauchen ein installiertes ffmpeg.

## Media Studio: Musik

`POST /api/studio/audio` mit `operation: "music"`, `model: "google-direct/lyria-4"` und `prompt` erzeugt ein Lied direkt bei Google. OpenRouter beschreibt für Musik nur einen Strom aus Rohdaten. Ein Lied kostet fest 0,10 $ und zählt zur gemeinsamen Monatsgrenze. Von Google abgelehnte Bestellungen kosten nichts.

- Länge (etwa 45 s bis 5 min) und „Instrumental only, no vocals“ gehören in den `prompt`, eigene Felder gibt es dafür nicht.
- Das MP3 bleibt, wie es kommt, samt Googles Kennzeichnung als KI-Musik.
- `music_models` in `GET /api/studio/audio` ist leer, solange nichts bestellt werden kann. `available` sagt dort nur etwas über Stimmen.
- Die Stimmenliste wird bei einem Verbindungsfehler ein zweites Mal geholt und als Datei aufgehoben, damit sie auch nach einem Neustart ohne Verbindung da ist.

Tests: `tests/test_studio_music.py`.

## Media Studio: Referenzbilder

- Als Vorlage gelten eigene Studio-Medien und Uploads aus dem Upload-Index. Angemeldete Nutzer bekommen nur ihre eigenen Uploads, ohne Administrator-Ausnahme. Ohne Benutzernamen (Einzelnutzer-Betrieb) gibt es keine Besitzerprüfung. Code: `_resolve_media_path` in `routes/studio/studio_routes.py`.
- Bei Fotomodellen, die ein Limit für Referenzbilder nennen (OpenRouter `input_references.max`, lokal `max_image_references`), werden Charakterbilder gleichmäßig gekürzt. Selbst angehängte Referenzen bleiben. Bliebe für einen Charakter kein Bild, antwortet die Route mit 400. Videomodelle: OpenRouter nennt kein Limit, es wird nicht gekürzt.

Tests: `tests/test_studio_reference_guards.py`.

## Logs ohne geheime URL-Pfade

Ausgehende URLs erscheinen in den Logs nur mit Schema, Host, Port und den Pfadsegmenten bekannter APIs. Alle anderen Segmente werden zu `***`, Zugangsdaten und Query-Werte entfallen. Grund: Manche MCP-Server weisen sich über ein geheimes Pfadsegment aus. Der Filter hängt an einzelnen Loggern (`_LOGGERS`). Schreibt eine neue Bibliothek oder ein neues Modul URLs, kommt ihr Logger dort dazu. Fehlt bei der Fehlersuche ein harmloses Segment, gehört es in `_SAFE_SEGMENTS`. Code: `src/log_url_filter.py`, Aufruf in `app.py`. Tests: `tests/test_log_url_filter.py`.

## Fitness-Coach

Daten unter `data/users/<user>/fitness_data` (`FITNESS_DATA_DIR`). Der Agent darf dieses Verzeichnis lesen. Code: `services/fitness/`.

## Verträge, die Upstream-Tests prüfen

Neue Fork-Dateien müssen diese Regeln einhalten, sonst schlagen Upstream-Tests fehl:

- Stylesheets in `index.html` tragen den gemeinsamen `?v=`-Token und stehen im Precache von `static/sw.js`. Ein Modul wird überall mit demselben `?v=`-Specifier importiert.
- `CACHE_NAME` folgt dem Muster `odysseus-v<N>-pr40-editor-precache`.
- Settings werden über `postSettings` in `static/js/settings/api.js` geschrieben.
- Jede gelesene `ODYSSEUS_*`-Variable hat einen Eintrag in `scripts/generate_env_reference.py`. Danach `website/configuration-reference.md` neu erzeugen.
- Upload-Grenzen werden in allen drei Compose-Dateien weitergereicht.

## Deploy-Hinweise

Update-Anleitung für eigene Instanzen: [upgrade-2026-11.md](upgrade-2026-11.md).


- `docker-compose.yml` nennt standardmäßig das Upstream-Image. Für Fork-Builds `ODYSSEUS_IMAGE` auf einen lokalen Namen setzen und mit `--build` starten.
- Der Upstream-Standardport ist 7011 (`APP_PORT`).
