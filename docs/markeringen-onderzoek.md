# Markeringen en notities synchroniseren: onderzoek (issue #8)

Stand: december 2026. Dit is onderzoek, er is niets gebouwd. Hieronder staat wat bekend is,
wat niet, en waarom een blinde bouw riskant is.

## Bron

Het enige openbare onderzoek dat ik vond, is een onderzoeksnotitie van een ander project
([PR 24](https://code.bas.es/arne/books/pulls/24), [issue 23](https://code.bas.es/arne/books/issues/23),
[bevindingen](https://code.bas.es/arne/books/src/branch/main/docs/kobo-annotations-spike-findings.md)).
Dat is een bron van een derde, geen documentatie van Kobo. Het verkeer is opgenomen van één echte Kobo.
Firmwareversie en toestel staan er niet bij. Controleer het dus op je eigen Kobo's voordat je erop bouwt.

## Wat bekend is

- De Kobo gebruikt voor markeringen een aparte dienst. Het adres staat in de opstartgegevens
  onder `reading_services_host`, standaard `readingservices.kobo.com`.
- Het toestel bewaart alleen de **host**. Een pad erachter gooit het weg. De verzoeken komen dus
  op de root van de server binnen en niet onder `/kobo/<token>/`. kobosync zou die paden naast
  de bestaande routes moeten aanbieden.
- Gezien zijn drie verzoeken:
  - `POST /api/v3/content/checkforchanges`: het toestel stuurt per boek (`ContentId`) een `etag`.
  - `PATCH /api/v3/content/<boek>/annotations`: een object met `updatedAnnotations`. Per markering
    een `id` (UUID van het toestel), `type` (alleen `highlight` gezien), `highlightColor`
    (zoals `#C6E09E`), `highlightedText`, `clientLastModifiedUtc` en een `location` met
    `chapterFilename`, `chapterProgress`, `chapterTitle`, `startChar`, `endChar`, `startPath`
    en `endPath` (bijvoorbeeld `span#kobo\.38\.2`).
  - `GET /api/UserStorage/Metadata`: gepagineerd. Het testaccount had geen notitieboeken.
- Elk verzoek draagt een `Authorization: Bearer <JWT>` van Kobo. kobosync kan de handtekening
  niet controleren, want Kobo heeft de sleutel. Het token wisselt ongeveer elk uur.

## Wat niet bekend is

- Het **antwoord** op `checkforchanges` en op `PATCH`. Zonder die vorm kan een markering nooit
  van het ene toestel naar het andere terugkomen. Alleen de kant van het toestel naar de server is
  gezien.
- Hoe **verwijderen** eruitziet, en hoe **notities** en andere typen eruitzien.
- Wat de etag-voorvoegsels `A:`, `B:` en `C:` betekenen.
- Of het `id` van een markering echt stabiel blijft, en welke firmwareversies zich zo gedragen.

## Waarom niet blind bouwen

- Een verzoek dat kobosync niet kent, krijgt nu `405`. Het onderzoek meldt dat de Kobo daarop
  **oneindig blijft herhalen** en blijft hangen op "Annotaties bijwerken". Wijst `reading_services_host`
  naar kobosync met een verkeerd antwoord, dan kan dat de Kobo's storen. Dat raakt je echte toestellen.
- Zonder werkende terugweg is er niets om te synchroniseren. Wat je zou bouwen, kan dan hooguit
  markeringen bewaren.
- Het toestel moet voor dit verkeer ingelogd zijn bij Kobo. Dat is bij jou al zo, want kobosync
  stuurt de Kobo-aankopen door.

## Voorstel voor het vervolg

1. **Alleen opnemen, niets veranderen.** Laat kobosync `reading_services_host` naar zichzelf wijzen
   (een instelling die standaard uit staat), laat elk verzoek ongewijzigd doorsturen naar
   `readingservices.kobo.com` en schrijf de verzoeken en antwoorden in het log. Dan is de
   terugweg met je eigen Kobo's vast te stellen, op echte data.
2. Pas als de antwoorden bekend zijn: markeringen van eigen boeken lokaal bewaren, en voor boeken
   uit de Kobo-winkel blijven doorsturen.

Stap 1 verandert het gedrag van je live toestellen (het adres in de opstartgegevens) en is
daarom niet zonder jouw akkoord gedaan.
