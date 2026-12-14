"""City selected before importing the parser or starting a Telegram worker."""

import os


CITY_SLUG = os.getenv("ROADSIGNAL_CITY", "krasnodar")
if CITY_SLUG == "krasnodar":
    CITY_ID = 35
    CITY_NAME = "Краснодар"
    CITY_CENTER = (45.03547, 38.975313)
elif CITY_SLUG == "novorossiysk":
    CITY_ID = 970
    CITY_NAME = "Новороссийск"
    CITY_CENTER = (44.723771, 37.768813)
else:
    raise ValueError("Неизвестный город ROADSignal")
