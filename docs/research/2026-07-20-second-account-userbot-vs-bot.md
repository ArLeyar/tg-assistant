# Второй Telegram-аккаунт под userbot: номер, покупка, userbot vs bot

> Дата: 2026-07-20 | Источники: 7 | Контекст: tg-assistant (telethon userbot hub)

## TL;DR

- Userbot'у номер нужен один раз (регистрация + восстановление). Дальше живёт session-строка. Критерий выбора номера: владею ли я им долго, а не примет ли SMS.
- Топ под постоянный userbot: физическая/eSIM prepaid SIM (владеешь, дешёвое восстановление) или Fragment (анонимный номер за TON, без SIM, навсегда, код логина приходит внутрь Telegram).
- Виртуальные SMS-номера (5sim/sms-activate/grizzly, $0.2-1) только для одноразовых: номер не твой, переиспользуется, восстановить аккаунт нечем, риск флага/бана.
- Готовые аккаунты не брать: продавец отожмёт, история спама = бан.
- Userbot vs Bot API — разные сущности. Только userbot читает историю и видит все чаты как человек.

## Userbot vs Bot API bot

| | Userbot (tg-assistant, telethon) | Bot (@BotFather, Bot API) |
|---|---|---|
| Что это | личный аккаунт под API | отдельная @bot-сущность |
| Номер/SIM | нужен (это юзер) | не нужен, только токен |
| История до подключения | да (`get_messages`, вся) | нет, никогда |
| Все сообщения в группе | да | только с выключенным privacy mode или как админ |
| Чужие личные чаты (DM) | да (твои чаты) | нет, только кто сам написал боту |
| Риск бана за автоматизацию | есть | почти нет, легально |

Источники: [core.telegram.org/bots/features](https://core.telegram.org/bots/features), [Bots FAQ](https://core.telegram.org/bots/faq)

## Про 24/7 и «24 часа истории»

Два разных 24ч, не путать:
- Bot API держит очередь апдейтов ~24ч, пока бот оффлайн И уже был в чате. Переживает короткий даунтайм. Это НЕ история.
- Историю до добавления бота Bot API не достаёт вообще. Чужие DM не видит в принципе.
- Userbot историю достаёт (`client.get_messages(chat, limit=N)`), поэтому при рестарте поллера ничего не теряется — доберёт пропущенное.

Вывод: «трекать все мои чаты как человек, включая старую переписку и DM» → только userbot. «Бот в конкретных группах, ловим только новое с момента добавления, даунтайм <24ч ок» → Bot API хватит, SIM не нужна.

## Номер: варианты, ранжир под userbot

| Способ | Владение | Риск бана | Цена | Вердикт |
|---|---|---|---|---|
| Физ. SIM / eSIM (локальная prepaid) | полное | низкий | ~$1-3 | лучший. Регаешь, вытаскиваешь session, SIM в тумбочку для восстановления |
| Fragment (TON) | полное, навсегда, анонимно | низкий | аукцион, десятки $ | лучший без SIM. Код логина приходит в сам Telegram |
| SLYNUMBER / Fanytel (dedicated mobile) | аренда помесячно | средний | $5-15/мес | ок если нужен чистый US mobile, но платишь вечно |
| 5sim / sms-activate / grizzly (virtual) | нет | высокий | $0.2-1 | только throwaway. Восстановить нельзя |
| Google Voice / burner (VoIP) | нет | очень высокий | free-$5 | Telegram флагует VoIP. Не брать |
| Готовый аккаунт | продавца | максимум | — | не брать |

Источники: [pixelscan](https://pixelscan.net/blog/best-virtual-numbers-for-telegram/), [vc.ru](https://vc.ru/telegram/2909430-kupit-nomer-dlya-telegram), [bitget](https://web3.bitget.com/en/academy/how-to-create-a-virtual-number-for-telegram-and-avoid-account-ban-risks)

## Где купить SIM в Индонезии

- Офиц. салон Telkomsel / XL / Indosat или киоск. Аэропорт Denpasar — дороже.
- Нужен паспорт: с 2018 обязательная регистрация SIM, продавец регает при тебе. Незареганная SIM код не примет надёжно.
- Старт ~15-50k IDR ($1-3). Telkomsel самый стабильный для приёма SMS.

## Против бана userbot

- Прогрев: свежий аккаунт не долбить API, первые дни минимум активности как человек.
- Прокси: свой резидентный/мобильный на аккаунт, не >2-3 акка на IP, не датацентр-IP.
- Session изоляция: одна session-строка на аккаунт, не шарить между устройствами.
- FloodWait: ждать указанное +10-20%, не обходить сменой сессии (привязан к аккаунту).
- Библиотека: LonamiWebs/Telethon заархивирован 21.02.2026 → смотреть поддерживаемые форки / Pyrofork.

Источники: [telegramscraper](https://telegramscraper.shop/blog/how-to-avoid-telegram-ban), [Telethon FAQ](https://docs.telethon.dev/en/stable/quick-references/faq.html)

## Рекомендация под tg-assistant

1. Купить локальную Indo prepaid SIM (Telkomsel, паспорт).
2. Зарегать второй аккаунт, вытащить session через `login.py`, положить в отдельный `.env`.
3. SIM держать для восстановления.
4. Второй аккаунт = второй поллер с отдельной session-папкой (telethon лочит sqlite, шарить нельзя). Крутить на Mac или, для честного 24/7, вынести на дешёвый VPS.

## Источники

| # | Title | URL | Trust |
|---|---|---|---|
| 1 | Telegram Bot Features (офиц.) | https://core.telegram.org/bots/features | HIGH |
| 2 | Telegram Bots FAQ (офиц.) | https://core.telegram.org/bots/faq | HIGH |
| 3 | Telethon FAQ (офиц. docs) | https://docs.telethon.dev/en/stable/quick-references/faq.html | HIGH |
| 4 | Best Virtual Numbers for Telegram 2026 | https://pixelscan.net/blog/best-virtual-numbers-for-telegram/ | MEDIUM |
| 5 | Купить номер для Telegram 2026 | https://vc.ru/telegram/2909430-kupit-nomer-dlya-telegram | MEDIUM |
| 6 | How to Avoid Getting Banned 2026 | https://telegramscraper.shop/blog/how-to-avoid-telegram-ban | MEDIUM |
| 7 | Virtual Number and Ban Risks | https://web3.bitget.com/en/academy/how-to-create-a-virtual-number-for-telegram-and-avoid-account-ban-risks | LOW |

## Methodology

- Углы: virtual/физ/eSIM номера RU+EN, ban-avoidance userbot, Bot API history/privacy limits, Fragment/TON.
- Инструменты: WebSearch x4 + WebFetch x1 + чтение репо (README/pyproject).
- Пробелы: точная цена/шаги Fragment TON не подтверждены (single-source по механике). Форки Telethon после архивации не проверялись глубоко.
