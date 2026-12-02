# Проба дорожных событий MapKit Full в Краснодаре

Патч к официальному примеру `map-routing` запрашивает один онлайн-маршрут при запуске Android-приложения. Приложение показывает первую отметку `ACCIDENT` со штатного маршрутизатора, если её координаты попали в согласованную зону Краснодара. На экране видны ID, координаты, описание при наличии и время чтения в UTC. Момент ДТП в типе `Event` отсутствует. При обновлении условий SDK перечитывает события маршрута, а при устаревании помечает результат. [Исходный пример](https://github.com/yandex/mapkit-android-demo/tree/c1dacbd7bb8500ff9a7c132f141e0021a607e91e/mapkit-samples/map-routing) · [Контракт маршрута](https://yandex.ru/maps-api/docs/mapkit/com/yandex/mapkit/directions/driving/DrivingRoute.html)

## Запуск

1. Подготовьте активный ключ MapKit с условиями, допускающими пробу в приложении, JDK 21, Android SDK 36 с Build Tools 36.0.0 и устройство или эмулятор Android 8.0 и выше. Ключ выпускается в Кабинете разработчика. [Начало работы с MapKit](https://yandex.ru/maps-api/docs/mapkit/android/generated/getting_started.html)
2. Из корня ROADSignal выполните в PowerShell. Команды создают отдельную копию примера рядом с ROADSignal.

   ```powershell
   $roadsignalPath = (Get-Location).Path
   $mapkitPath = Join-Path (Split-Path $roadsignalPath -Parent) 'roadsignal-mapkit-probe'
   git clone --filter=blob:none --sparse https://github.com/yandex/mapkit-android-demo.git $mapkitPath
   git -C $mapkitPath checkout --detach c1dacbd7bb8500ff9a7c132f141e0021a607e91e
   git -C $mapkitPath sparse-checkout set mapkit-samples
   git -C $mapkitPath apply --check "$roadsignalPath\experiments\mapkit_route\krasnodar.patch"
   git -C $mapkitPath apply "$roadsignalPath\experiments\mapkit_route\krasnodar.patch"
   ```

3. Откройте `mapkit-samples` в Android Studio. Укажите `MAPKIT_API_KEY` в локальном `mapkit-samples/local.properties`. Android Studio записывает туда путь к установленному SDK. Выберите модуль `map-routing` и нажмите **Run**. Для запуска из PowerShell с подключённым устройством доступны те же действия.

   ```powershell
   Set-Location (Join-Path $mapkitPath 'mapkit-samples')
   .\gradlew.bat :map-routing:installDebug
   adb shell am start -n com.yandex.mapkitdemo.routing/.Activity
   ```

## Критерий пробы

Нужна полученная без ручного выбора отметка `ACCIDENT` с непустым ID, координатами внутри зоны и условиями маршрута, которые SDK считает актуальными. Сопоставьте её с отметкой штатной карты в момент сеанса. Пустой список говорит только о запрошенном маршруте. Полученную строку приложение показывает на экране без записи в SQLite и рассылки.

На чистой копии указанного коммита проверены применение патча и XML-разметка. Сборка Android и чтение реального ДТП пока не проверены. В рабочем окружении нет SDK Android и настроенного ключа MapKit.
