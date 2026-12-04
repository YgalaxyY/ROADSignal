# RES-001-WEB. Видимая отметка в публичном интерфейсе

## Условия и воспроизведение

1. Открыть [дорожную ситуацию Краснодара](https://yandex.com/maps/35/krasnodar/traffic/?ll=38.975313%2C45.035470&z=13) обычным браузером. «Пробки» и «Дорожные события» должны быть активны. Проверять режим «сейчас».
2. Раскрыть «Ограничения движения». Записать, какие типы отображаются. Для видимого значка ДТП открыть карточку обычным кликом.
3. Сверить заголовок, отображаемое время и доступные поля в видимом интерфейсе или дереве доступности. Закрыть карточку и проверить, остаётся ли её заголовок среди видимых элементов. Открыть тот же значок повторно.
4. Сохранить время наблюдения и минимальные обезличенные поля. Сравнить URL до и после. При отсутствии разметки или карточки указать, что было видно в данном окне. При требовании CAPTCHA или авторизации прекратить проверку этого сеанса.

## Наблюдение 1 декабря 2026 года

- На масштабе 13 панель «Ограничения движения» выдала шесть карточек с типом «Перекрытие движения». Слой дорожных событий при этом показал отдельный видимый значок, открывший карточку «ДТП» восточнее ориентира «Табаккомбинат».
- При чтении в 18:42:08 МСК карточка показала «Средний ряд.» и «1 декабря, 18:23». Заголовок и время доступны дереву браузера после клика. Имя из карточки исключено из отчёта. В тексте карточки ID, точная координата и готовая ссылка не показаны.
- После закрытия заголовок «ДТП» исчез из дерева. После повторного открытия к 18:42:33 МСК появились тот же заголовок и та же отметка времени. Наблюдение подтверждает повторное чтение видимой карточки. Оно не выражает частоту обновления источника или момент первого появления метки.
- Разница между показанным временем и ручным чтением — около 19 минут. Смысл времени в карточке и задержка автоматического обнаружения в этой пробе не измерены. Камера карты задаётся центром и масштабом. Её координаты не являются координатами ДТП.
- Полный адрес вкладки после обновления состояния карты содержал параметр `trfev` с непрозрачным значением выбранной отметки. При однократном открытии того же полного адреса в новой вкладке к 23:40:25 МСК карта убрала параметр и не показала карточку. Проверили это по URL и видимому дереву. Причина и точное время исчезновения неизвестны. Параметр пригоден как наблюдаемый ссылочный признак, его стабильность и связь с идентификатором в API или DataLens неизвестны.

Проверка использовала только штатные действия интерфейса. Автоматический сбор, пакетное извлечение и запросы к внутренним службам не выполнялись. [Анализ метода](../../docs/research/WEB_MONITORING.md)

## Наблюдение 4 декабря 2026 года

- В уже открытой обычной вкладке Chrome на Windows наблюдали дорожный вид Краснодара с центром `45.047886, 39.018138` и `z=12.14`. Слой был включён и подписан `Traffic alerts`, время дорожной ситуации — `now`.
- К 09:47:35 МСК после клика прочитали карточку `Accident` с полем «Правый ряд.» и временем `December 4, 09:38`. В адресе на время открытия появился `trfev`. При закрытии карточки параметр исчез, положение и масштаб карты сохранились. Место до улицы или координат сама карточка не уточняла.
- Исходный вид после закрытия карточки зафиксировали в 09:47:44 МСК. Дальше работа продолжилась на локальной фикстуре автономного наблюдения по [POC-007](../../docs/TASKS.md#poc-007).
- Владелец отдельно сообщил, что в обычной вкладке дорожные отметки появляются и исчезают без перезагрузки страницы. Времена отдельных изменений и задержку обнаружения не измеряли.

## Уточнение места по значку 4 декабря 2026 года

В 10:44–10:47 МСК в открытом Chrome прочитали две карточки `Accident` на одном участке Краснодара. В карточках были ряд и время. Для каждой отметки закрыли карточку ДТП, вызвали `What's here?` по той же экранной точке и прочитали карточку места.

| Время на карточке | Ряд | Место, показанное картой | Координаты выбранной точки |
|---|---|---|---|
| 10:14 | Левый | Микрорайон 9-й километр | `45.076376, 38.986254` |
| 10:05 | Правый | Ростовское шоссе, 1-й километр | `45.063570, 38.985450` |

В обоих случаях `whatshere[point]` в публичном URL содержал те же координаты в порядке долгота, широта. `ll` относился к камере. В доступном интерфейсе видны пункт меню `What's here?`, заголовок карточки места и кнопка с координатами. Открытие карточки места могло изменить масштаб. После второго уточнения кнопка Chrome «Назад» вернула прежний дорожный вид с тем же центром и масштабом. Точки относятся к положению значков на экране, поэтому место ДТП помечается приблизительным.

В 10:55 МСК на крупном виде `z=17.76` был виден значок с подписью `In the left lane` на Ростовском шоссе рядом с примыканием Солнечной улицы. Масштаб показал отдельную проезжую часть и перекрёсток. Совпадение `trfev` с ранее прочитанной карточкой на этом виде не проверялось.

## DevTools для первого пилота

Откройте дорожный вид Краснодара вручную. Сохранённый ориентир камеры `ll=38.975313,45.03547`, `z=13`. Если выбранная отметка лучше видна на `z=14`, запишите этот масштаб. Включите слой дорожных событий, плоский вид и светлую тему. Для сопоставления с пилотом используйте масштаб браузера 100%, desktop viewport 1280 × 720 и DPR 1. Если размер окна мешает, задайте эти значения через Responsive в Device Toolbar. [Параметры viewport в DevTools](https://developer.chrome.com/docs/devtools/device-mode/)

Затем проверьте прямое открытие того же `yandex.ru` URL в чистом сеансе Chromium. Парсер открывает новый контекст и проверяет состояние слоя и плоского вида. Если режимы появляются только после ручного переключения, запишите, каких именно действий не хватает при запуске. После перезагрузки страницы выполните блок Console повторно.

Один раз выполните этот блок в Console. Он читает видимый DOM и параметры адресной строки. `watchClick()` выводит координаты следующего ручного клика.

```javascript
var roadPilot = (() => {
  const rect = el => el?.getBoundingClientRect().toJSON() ?? null;
  const visible = el => {
    const box = el.getBoundingClientRect();
    return box.width > 0 && box.height > 0 && getComputedStyle(el).visibility === 'visible';
  };
  const matches = selector => [...document.querySelectorAll(selector)].filter(visible);
  const describe = el => el ? {
    tag: el.tagName,
    attributes: Object.fromEntries(['id', 'class', 'role', 'aria-checked', 'aria-pressed',
      'aria-expanded', 'data-state', 'data-testid'].map(key => [key, el.getAttribute(key)])),
    checked: typeof el.checked === 'boolean' ? el.checked : null,
    boxCss: rect(el)
  } : null;
  const unique = selector => {
    const elements = matches(selector);
    if (elements.length !== 1) throw new Error(`Ожидался один видимый элемент, найдено ${elements.length}`);
    return elements[0];
  };
  const view = () => {
    const query = new URL(location.href).searchParams;
    const coords = (query.get('ll') ?? '').split(',');
    const [longitude, latitude] = coords.map(Number);
    const hasCenter = query.getAll('ll').length === 1 && coords.length === 2 &&
      coords.every(value => value.trim()) && Math.abs(latitude) <= 85.051128 && Math.abs(longitude) <= 180;
    const z = query.get('z');
    const zoom = z?.trim() ? Number(z) : NaN;
    return {
      baseUrl: location.origin + location.pathname,
      center: hasCenter ? { latitude, longitude } : null,
      zoom: query.getAll('z').length === 1 && zoom >= 0 && zoom <= 24 ? zoom : null,
      trfev: query.getAll('trfev'),
      viewportCss: { width: innerWidth, height: innerHeight },
      dpr: devicePixelRatio,
      visualScale: visualViewport?.scale ?? null,
      browserPrefersLight: matchMedia('(prefers-color-scheme: light)').matches
    };
  };
  const card = () => {
    const cards = matches('.traffic-road-event-balloon');
    const el = cards.length === 1 ? cards[0] : null;
    const field = suffix => el?.querySelector(`.traffic-road-event-content-view__${suffix}`)
      ?.innerText?.trim() || null;
    return { ...view(), visibleCards: cards.length, boxCss: rect(el), title: field('title'),
      description: field('description'), shownTime: field('time'), source: field('source-link') };
  };
  return {
    view,
    node: describe,
    check: selector => ({ css: selector, all: document.querySelectorAll(selector).length,
      visible: matches(selector).map(describe) }),
    card,
    point: (selector, x, y) => {
      const el = unique(selector);
      const box = rect(el);
      const clientX = box.left + x, clientY = box.top + y;
      const top = document.elementFromPoint(clientX, clientY);
      return { x, y, clientX, clientY, inRegion: x >= 0 && y >= 0 && x < box.width && y < box.height,
        hitInsideMap: Boolean(top && el.contains(top)), top: describe(top) };
    },
    watchClick: selector => {
      const el = unique(selector);
      el.addEventListener('click', event => {
        const box = rect(el);
        console.log({ clientX: event.clientX, clientY: event.clientY,
          x: event.clientX - box.left, y: event.clientY - box.top, mapBoxCss: box });
      }, { once: true, passive: true, capture: true });
    }
  };
})();
```

Выберите элемент в Elements через `Ctrl+Shift+C`, затем выполните `roadPilot.node($0)`. ПКМ по выбранному элементу → **Copy → Copy selector** даёт начальный CSS-селектор. Проверяйте его командами ниже. Для полезной области карты нужен один элемент в DOM и ненулевой CSS-прямоугольник. Для состояния слоя и плоского вида добавьте условие по реально наблюдаемому атрибуту. Такой селектор должен давать один видимый элемент в нужном состоянии и ноль в противоположном. Для `ready` требуется признак отрисовки дорожного слоя. Холст может быть видим во время загрузки. [Работа с выбранным узлом в Console](https://developer.chrome.com/docs/devtools/console/utilities)

```javascript
roadPilot.view()
roadPilot.node($0)
roadPilot.check('CSS_ИЗ_COPY_SELECTOR')
roadPilot.watchClick('CSS_КАРТЫ') // затем вручную нажмите значок ДТП
roadPilot.card()                  // до клика, с карточкой и после закрытия
roadPilot.point('CSS_КАРТЫ', 100, 100) // подставьте реальные x и y кандидата
```

До клика и после закрытия ожидаются `visibleCards: 0` и `trfev: []`. При открытии ожидаются одна видимая карточка, заголовок «ДТП» и ровно один непустой `trfev`. Сравните `center`, `zoom` и `mapBoxCss` до и после. При появлении боковой панели повторно измерьте область. Для разрешённого снимка выделите узел карты и в `Ctrl+Shift+P` выберите **Capture node screenshot**. Размер PNG должен совпадать с CSS-областью при DPR 1. Исходный кадр сохраняйте с закрытой карточкой, снимок карточки отдельно. [Скриншот узла в DevTools](https://developer.chrome.com/blog/new-in-devtools-62#screenshots_of_specific_html_nodes)
