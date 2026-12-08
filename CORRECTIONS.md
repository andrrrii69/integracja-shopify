# Korekty inFakt — etap testowy

Nie scalać z main ani nie wdrażać automatycznie. Moduł nie wystawia faktur korygujących.
Istniejąca ścieżka orders/create pozostaje bez zmian.

## Co działa
- Odbiór podpisanych webhooków orders/cancelled, orders/edited, orders/updated, orders/paid, refunds/create.
- Trwała kolejka SQLite (wymaga zamontowanego dysku), deduplikacja topic + event_id.
- Odczyt aktualnego zamówienia GraphQL i oryginalnej faktury, plan różnic ilości/cen oraz kontrola sum.
- Tryb off domyślnie, preview wyłącznie po konfiguracji.
- Funkcja record_baseline wymaga jawnego importu zweryfikowanego mapowania pozycji Shopify do faktury; nie jest automatycznie wywoływana. Bez mapowania zdarzenie otrzymuje status review.

## Konfiguracja środowiska testowego
CORRECTIONS_MODE=preview
CORRECTIONS_DB_PATH=/var/data/corrections.sqlite3
SHOPIFY_SHOP_DOMAIN=<nazwa>.myshopify.com
SHOPIFY_ADMIN_ACCESS_TOKEN=<sekret, read_orders i dostęp do odpowiednich danych>
INFAKT_API_KEY=<klucz>
INFAKT_HOST=<host środowiska>
SHOPIFY_WEBHOOK_SECRET=<sekret>

Nie umieszczać sekretów w GitHub. Dysk /var/data musi być faktycznie trwały; darmowy Render nie zapewnia tego. Uruchomienie workera: python corrections.py (jednorazowe opróżnienie kolejki; nie jest automatycznie uruchamiany przez aplikację). Wymagany jeden worker. Nie włączać webhooków produkcyjnych w tym etapie.

## Blokery przed produkcją
1. Zweryfikować API korekt inFakt w sandboxie: dokładny kontrakt, jednostki cen, pola dat, odpowiedź async, pary przed/po i ilości zero.
2. Automatyczne mapowanie faktycznie wystawionych pozycji do Shopify, migracja starych faktur po external_id i odczyt wszystkich poprzednich korekt.
3. Trwały outbox, pojedyncza blokada per zamówienie, uzgodnienie nieznanego wyniku POST przed ponowieniem. Nie zakładać, że lokalny identyfikator gwarantuje idempotencję inFakt.
4. Zweryfikować semantykę GraphQL cen po rabatach i zwrotach, dostawę, VAT, rounding, edycje i zwroty, także starsze zamówienia. Rozbieżności pozostają do ręcznej kontroli.
5. Ustalić warunki korekt z księgowością, wysyłkę klientom/KSeF i osobno aktualizację płatności. Webhook paid obecnie tylko inicjuje podgląd.
6. Zabezpieczyć oryginalne wystawianie faktur przed powtórkami po restarcie i potwierdzaniem błędnych żądań kodem 200.

Podgląd porównuje z oryginalną fakturą, nie z sumą poprzednich korekt. Nie wolno go automatycznie wysyłać jako dokument księgowy.
