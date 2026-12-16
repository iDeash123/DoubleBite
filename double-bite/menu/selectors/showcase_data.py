from typing import Any

from django.conf import settings
from django.templatetags.static import static


def _showcase_static_url(filename: str) -> str:
    relative_path = f'images/showcase/{filename}'
    try:
        return static(relative_path)
    except ValueError:
        static_url = getattr(settings, 'STATIC_URL', '/static/') or '/static/'
        if not static_url.startswith('/'):
            static_url = f'/{static_url}'
        return f'{static_url.rstrip("/")}/{relative_path}'


DEFAULT_HERO_DISHES: list[dict[str, Any]] = [
    {
        'id': None,
        'title': 'Truffle Wagyu Burger',
        'subtitle': 'Бріош · Мармурова яловичина · Трюфельний айолі',
        'tag': '01 · HAUTE BURGER',
        'badge': 'ФЛАГМАНСЬКА СТРАВА',
        'description': (
            'Фірмовий бургер з витриманою мармуровою яловичиною сухого визрівання, '
            'соусом з чорного трюфеля, карамелізованою цибулею та вершковим чедером '
            'у свіжоспеченій булочці бріош.'
        ),
        'taste_notes': (
            'Насичений умамі, земляні ноти чорного трюфеля, соковита мармурова текстура'
        ),
        'price': '485',
        'weight_grams': 380,
        'calories': 680,
        'prep_time': '15 хв',
        'image': _showcase_static_url('photo-1568901346375-23c9450c58cd.webp'),
        'bg_watermark': 'HAUTE BURGER',
    },
    {
        'id': None,
        'title': 'Quattro Formaggi al Tartufo',
        'subtitle': 'Горгонзола · Fior di Latte · Пармезан 24 міс. · Трюфельний мед',
        'tag': '02 · NEAPOLITAN PIZZA',
        'badge': '48H FERMENTATION',
        'description': (
            'Біла неаполітанська піца на повітряному тісті 48-годинної холодної '
            'ферментації з чотирма витриманими сирами та акацієвим медом з білим трюфелем.'
        ),
        'taste_notes': (
            'Вершково-пікантний контраст, медово-трюфельний посмак, хрусткий бортик'
        ),
        'price': '420',
        'weight_grams': 460,
        'calories': 820,
        'prep_time': '12 хв',
        'image': _showcase_static_url('photo-1513104890138-7c749659a591.webp'),
        'bg_watermark': 'NEAPOLITAN PIZZA',
    },
    {
        'id': None,
        'title': 'Wild Salmon & Avocado Bowl',
        'subtitle': 'Норвезький лосось · Авокадо Hass · Кіноа · Едамаме',
        'tag': '03 · FRESH BOWL',
        'badge': 'HEALTHY FLOW',
        'description': (
            'Збалансований боул з охолодженим норвезьким лососем, стиглим кремовим '
            'авокадо Hass, органічною кіноа, бобами едамаме та цитрусово-кунжутною заправкою.'
        ),
        'taste_notes': (
            'Свіжий океанічний смак, оксамитова ніжність авокадо, хрусткі нутрієнти'
        ),
        'price': '390',
        'weight_grams': 340,
        'calories': 420,
        'prep_time': '10 хв',
        'image': _showcase_static_url('photo-1546069901-ba9599a7e63c.webp'),
        'bg_watermark': 'FRESH BOWL',
    },
    {
        'id': None,
        'title': 'Basque Burnt Cheesecake',
        'subtitle': 'Карамелізована скоринка · Ваніль Bourbon · Тануча серцевина',
        'tag': '04 · CRAFT PASTRY',
        'badge': 'CHEF SIGNATURE',
        'description': (
            'Легендарний сан-себастьянський чізкейк з випаленою до гірко-солодкого '
            'карамельного відтінку поверхнею та оксамитовою рідкою текстурою в середині.'
        ),
        'taste_notes': (
            'Карамелізована скоринка, тануча вершкова ніжність, '
            'бурбонська мадагаскарська ваніль'
        ),
        'price': '220',
        'weight_grams': 190,
        'calories': 340,
        'prep_time': '5 хв',
        'image': _showcase_static_url('photo-1533134242443-d4fd215305ad.webp'),
        'bg_watermark': 'BURNT CHEESECAKE',
    },
]

DEFAULT_COLLECTIONS_DATA: list[dict[str, Any]] = [
    {
        'index': 1,
        'tag': '01 · HAUTE BURGERS',
        'slug': 'burgers',
        'title': 'Авторські Бургери',
        'subtitle': 'Булочки бріош власної випічки · Мармурова яловичина',
        'description': (
            'Фірмова серія бургерів з добірної витриманої мармурової яловичини, '
            'авторськими трюфельними соусами та хрусткими булочками бріош із власної пекарні.'
        ),
        'dishes': [
            {
                'id': None,
                'title': 'Truffle Wagyu Burger',
                'description': (
                    'Котлета з мармурової яловичини, трюфельний крем-сир, '
                    'карамелізована цибуля у бріоші.'
                ),
                'price': '485',
                'weight_grams': 380,
                'calories': 680,
                'image': _showcase_static_url('photo-1568901346375-23c9450c58cd.webp'),
            },
            {
                'id': None,
                'title': 'Double Smoky Cheddar',
                'description': (
                    'Подвійна яловича котлета, копчений сир чедер, бекон, '
                    'соус BBQ з бурбоном.'
                ),
                'price': '440',
                'weight_grams': 410,
                'calories': 790,
                'image': _showcase_static_url('photo-1550547660-d9450f859349.webp'),
            },
            {
                'id': None,
                'title': 'Crispy Truffle Chicken',
                'description': (
                    'Хрустке куряче філе панко, трюфельний айолі, '
                    'мариновані огірки та айсберг.'
                ),
                'price': '380',
                'weight_grams': 360,
                'calories': 610,
                'image': _showcase_static_url('photo-1625813506062-0aeb1d7a094b.webp'),
            },
        ],
    },
    {
        'index': 2,
        'tag': '02 · NEAPOLITAN PIZZA',
        'slug': 'pizza',
        'title': 'Неаполітанська Піца',
        'subtitle': '48-годинна ферментація тіста · Томати San Marzano',
        'description': (
            'Традиційна піца за неаполітанським стандартом: італійське борошно Caputo, '
            'випікання за 450°C, солодкі томати пелаті та молода моцарела.'
        ),
        'dishes': [
            {
                'id': None,
                'title': 'Quattro Formaggi al Tartufo',
                'description': (
                    'Горгонзола, fior di latte, фонтіна, пармезан 24 міс., '
                    'білий трюфельний мед.'
                ),
                'price': '420',
                'weight_grams': 460,
                'calories': 820,
                'image': _showcase_static_url('photo-1513104890138-7c749659a591.webp'),
            },
            {
                'id': None,
                'title': 'Margherita D.O.P.',
                'description': (
                    'Томати San Marzano, моцарела fior di latte, свіжий зелений '
                    'базилік, оливкова олія.'
                ),
                'price': '290',
                'weight_grams': 420,
                'calories': 720,
                'image': _showcase_static_url('photo-1574071318508-1cdbab80d002.webp'),
            },
            {
                'id': None,
                'title': 'Pepperoni Hot Honey',
                'description': (
                    'Пікантна салямі піканте, плавлена моцарела, томатний соус, '
                    'пластівці чилі та гострий мед.'
                ),
                'price': '350',
                'weight_grams': 440,
                'calories': 880,
                'image': _showcase_static_url('photo-1628840042765-356cda07504e.webp'),
            },
        ],
    },
    {
        'index': 3,
        'tag': '03 · FRESH BOWLS',
        'slug': 'bowls-salads',
        'title': 'Свіжі Боули & Салати',
        'subtitle': 'Дикий лосось · Стигле авокадо Hass · Органічна кіноа',
        'description': (
            'Легкі та нутрієнтно насичені композиції зі свіжою рибою, '
            'суперфудами, бобами едамаме та авторськими цитрусовими дресингами.'
        ),
        'dishes': [
            {
                'id': None,
                'title': 'Wild Salmon & Avocado Bowl',
                'description': (
                    'Норвезький лосось, авокадо Hass, кіноа, боби едамаме, '
                    'огірок, кунжутний дресинг.'
                ),
                'price': '390',
                'weight_grams': 340,
                'calories': 420,
                'image': _showcase_static_url('photo-1546069901-ba9599a7e63c.webp'),
            },
            {
                'id': None,
                'title': 'Burrata Con Pomodorini',
                'description': (
                    'Вершкова фермерська бурата, печені чері, базиліковий песто, '
                    'хрустка фокача.'
                ),
                'price': '360',
                'weight_grams': 310,
                'calories': 380,
                'image': _showcase_static_url('photo-1592417817098-8f3d69109853.webp'),
            },
            {
                'id': None,
                'title': 'Tuna Tataki Poke Bowl',
                'description': (
                    'Опалений тунець у кунжуті, чука, маринований імбир, '
                    'соус понзу, рис Akita.'
                ),
                'price': '410',
                'weight_grams': 350,
                'calories': 440,
                'image': _showcase_static_url('photo-1579871494447-9811cf80d66c.webp'),
            },
        ],
    },
    {
        'index': 4,
        'tag': '04 · CRAFT PASTRY & DRINKS',
        'slug': 'desserts',
        'title': 'Десерти & Спешелті Напої',
        'subtitle': 'Баскський чізкейк · Церемоніальна матча з Кіото',
        'description': (
            'Витончений фінал гастрономічного досвіду: класичний сан-себастьянський '
            'чізкейк та автентична японська матча найвищого ґатунку.'
        ),
        'dishes': [
            {
                'id': None,
                'title': 'Basque Burnt Cheesecake',
                'description': (
                    'Карамелізований баскський чізкейк з ніжною танучою серцевиною '
                    'та мадагаскарською ваніллю.'
                ),
                'price': '220',
                'weight_grams': 190,
                'calories': 340,
                'image': _showcase_static_url('photo-1533134242443-d4fd215305ad.webp'),
            },
            {
                'id': None,
                'title': 'Ceremonial Matcha Latte',
                'description': (
                    'Церемоніальний японський зелений чай з Кіото на рослинному '
                    'вівсяному молоці.'
                ),
                'price': '160',
                'weight_grams': 250,
                'calories': 120,
                'image': _showcase_static_url('photo-1536256263959-770b48d82b0a.webp'),
            },
            {
                'id': None,
                'title': 'Almond Croissant & Espresso',
                'description': (
                    'Листковий круасан з мигдалевим франжипаном та подвійний шот '
                    'арабіки Ефіопія.'
                ),
                'price': '180',
                'weight_grams': 180,
                'calories': 390,
                'image': _showcase_static_url('photo-1509440159596-0249088772ff.webp'),
            },
        ],
    },
    {
        'index': 5,
        'tag': "05 · CHEF'S TASTING SETS",
        'slug': 'sets',
        'title': 'Дегустаційні Сети',
        'subtitle': 'Авторські гастро-сети для компаній та подій',
        'description': (
            'Вивірені сети страв від бренд-шефа, створені для бездоганного '
            'поєднання смаків та святкової атмосфери вдома чи в офісі.'
        ),
        'dishes': [
            {
                'id': None,
                'title': 'Double Bite Signature Duo',
                'description': (
                    'Truffle Wagyu Burger, картопляні діпи з трюфельним айолі '
                    'та крафтовий лимонад.'
                ),
                'price': '560',
                'weight_grams': 650,
                'calories': 980,
                'image': _showcase_static_url('photo-1568901346375-23c9450c58cd.webp'),
            },
            {
                'id': None,
                'title': 'Italian Evening Tasting Set',
                'description': (
                    'Піца Quattro Formaggi, бурата con pomodorini, фокача '
                    'та два десерти на вибір.'
                ),
                'price': '890',
                'weight_grams': 990,
                'calories': 1520,
                'image': _showcase_static_url('photo-1513104890138-7c749659a591.webp'),
            },
            {
                'id': None,
                'title': 'Healthy Balance Gourmet Set',
                'description': (
                    'Wild Salmon Bowl, зелений смузі суперфуд та чіа-пудинг '
                    'на мигдалевому молоці.'
                ),
                'price': '520',
                'weight_grams': 580,
                'calories': 620,
                'image': _showcase_static_url('photo-1546069901-ba9599a7e63c.webp'),
            },
        ],
    },
]
