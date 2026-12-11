from typing import Any

SUPPORT_AGENT_TOOLS: list[dict[str, Any]] = [
    {
        'type': 'function',
        'function': {
            'name': 'check_order_status',
            'description': (
                'Отримати актуальний статус доставки замовлення, орієнтовний час '
                'прибуття (ETA) та адресу за номером замовлення.'
            ),
            'parameters': {
                'type': 'object',
                'properties': {
                    'order_id': {
                        'type': 'string',
                        'description': (
                            'Номер замовлення у форматі DB-0001 або числовий ID '
                            "(наприклад: 'DB-0001' або '1042')"
                        ),
                    }
                },
                'required': ['order_id'],
            },
        },
    },
    {
        'type': 'function',
        'function': {
            'name': 'search_dishes',
            'description': (
                'Гібридний пошук і підбір доступних страв та напоїв у меню з '
                'точним складом, КБЖУ, алергенами та обмеженнями '
                "(категорії: 'drinks', 'pizza', 'sushi', 'burgers', 'desserts', "
                "'bowls-salads', 'sets'). Фільтри алергенів, вагітності, "
                'веганства, ціни та калорійності виконуються строго в SQL. '
                'Якщо у знайденої страви порожній склад (ingredients) при '
                'запиті про тяжку алергію — порадь уточнити у оператора. '
                'Обов’язково викликай цей інструмент при підборі страв!'
            ),
            'parameters': {
                'type': 'object',
                'properties': {
                    'query': {
                        'type': 'string',
                        'description': (
                            "Ключове слово або опис пошуку (наприклад: 'піца', "
                            "'рол', 'бургер', 'салат', 'лимонад')"
                        ),
                    },
                    'category_slug': {
                        'type': 'string',
                        'description': (
                            "Слаг категорії: 'drinks' (для напоїв, фрешів, "
                            "чаю, кави), 'pizza', 'sushi', 'burgers', "
                            "'desserts', 'bowls-salads', 'sets'"
                        ),
                    },
                    'max_price': {
                        'type': 'number',
                        'description': 'Максимальна ціна страви у гривнях',
                    },
                    'is_vegetarian': {
                        'type': 'boolean',
                        'description': 'Фільтр лише вегетаріанських страв',
                    },
                    'is_vegan': {
                        'type': 'boolean',
                        'description': 'Фільтр лише веганських страв',
                    },
                    'is_spicy': {
                        'type': 'boolean',
                        'description': 'Фільтр гострих або негострих страв',
                    },
                    'max_calories': {
                        'type': 'integer',
                        'description': 'Максимальна калорійність (ккал)',
                    },
                    'exclude_allergens': {
                        'type': 'array',
                        'items': {'type': 'string'},
                        'description': (
                            'Список кодів або назв алергенів для виключення '
                            "(наприклад: ['sesame', 'nuts', 'lactose', 'gluten', "
                            "'peanuts', 'fish', 'crustaceans', 'soy', 'eggs', "
                            "'mustard', 'celery'])"
                        ),
                    },
                    'safe_for_pregnancy': {
                        'type': 'boolean',
                        'description': (
                            'Якщо true — повертає лише страви, безпечні для '
                            'вагітних та без сирої риби'
                        ),
                    },
                    'limit': {
                        'type': 'integer',
                        'minimum': 1,
                        'maximum': 20,
                        'description': 'Максимальна кількість результатів (1–20, за замовчуванням 10)',
                    },
                },
            },
        },
    },
    {
        'type': 'function',
        'function': {
            'name': 'recognize_dish_from_attachment',
            'description': (
                'Зіставити розпізнану на фото/скріншоті клієнта страву з доступним '
                'меню Double Bite. Якщо клієнт явно хоче замовити '
                '(user_wants_to_order=true), впевненість confidence >= 0.85 і '
                'знайдено рівно одну доступну страву без конфліктуючих опцій — '
                'одразу додає її в кошик і повертає upsell_candidates; якщо '
                'фото без тексту, питання «Що це?», confidence < 0.85 або '
                'знайдено 2+ кандидати — повертає точні позиції з цінами з БД '
                'для підтвердження клієнтом.'
            ),
            'parameters': {
                'type': 'object',
                'properties': {
                    'attachment_id': {
                        'type': 'integer',
                        'description': 'ID прикріпленого фото з поточного повідомлення клієнта',
                    },
                    'detected_dish_name': {
                        'type': 'string',
                        'description': 'Розпізнана назва страви або сету із зображення',
                    },
                    'detected_keywords': {
                        'type': 'array',
                        'items': {'type': 'string'},
                        'description': 'Ключові слова та інгредієнти, видимі на фото',
                    },
                    'confidence': {
                        'type': 'number',
                        'minimum': 0,
                        'maximum': 1,
                        'description': 'Рівень впевненості розпізнавання від 0.0 до 1.0',
                    },
                    'user_wants_to_order': {
                        'type': 'boolean',
                        'description': (
                            'true, якщо клієнт явно просить додати чи замовити цю '
                            'страву («Хочу цей сет», «Додай», «Замовлю це»); false, '
                            'якщо прислано просто фото без тексту або питання «Що це?»'
                        ),
                    },
                },
                'required': [
                    'attachment_id',
                    'detected_dish_name',
                    'confidence',
                    'user_wants_to_order',
                ],
            },
        },
    },
    {
        'type': 'function',
        'function': {
            'name': 'get_active_promotions',
            'description': (
                'Отримати актуальні активні акції та знижки Double Bite з бази '
                'даних із перевіркою доступності (eligible_now) відносно '
                'поточної суми кошика клієнта.'
            ),
            'parameters': {
                'type': 'object',
                'properties': {
                    'cart_total': {
                        'type': 'number',
                        'description': (
                            'Поточна сума кошика у гривнях '
                            "(необов'язково: якщо не передано, береться з "
                            'поточного кошика клієнта)'
                        ),
                    },
                },
            },
        },
    },
    {
        'type': 'function',
        'function': {
            'name': 'get_faq_answer',
            'description': (
                'Гібридний пошук у базі знань Double Bite: умови доставки, '
                'мінімальна сума замовлення, години роботи, способи оплати, '
                'повернення.'
            ),
            'parameters': {
                'type': 'object',
                'properties': {
                    'query': {
                        'type': 'string',
                        'description': (
                            "Запитання або тема (наприклад: 'вартість доставки', "
                            "'графік роботи')"
                        ),
                    }
                },
                'required': ['query'],
            },
        },
    },
    {
        'type': 'function',
        'function': {
            'name': 'add_to_cart',
            'description': (
                'Автономно додати страву та обраний модифікатор до кошика клієнта. '
                'Обов’язково викликай цей інструмент, коли клієнт просить додати '
                'будь-яку страву! Можна вказувати dish_id АБО назву страви dish_name. '
                'При додаванні основної страви (upsell_group=main) може повернути '
                '1–2 доступні кандидати допродажу в upsell_candidates (максимум '
                'один раз за цикл замовлення).'
            ),
            'parameters': {
                'type': 'object',
                'properties': {
                    'dish_id': {
                        'type': 'integer',
                        'description': 'Числовий ID страви (якщо відомий)',
                    },
                    'dish_name': {
                        'type': 'string',
                        'description': (
                            'Назва або частина назви страви для додавання '
                            "(наприклад: 'Піца Буррата', 'Пепероні')"
                        ),
                    },
                    'quantity': {
                        'type': 'integer',
                        'description': 'Кількість порцій (за замовчуванням 1)',
                    },
                    'option_id': {
                        'type': 'integer',
                        'description': "ID опції чи розміру страви (необов'язково)",
                    },
                },
            },
        },
    },
    {
        'type': 'function',
        'function': {
            'name': 'update_cart_quantity',
            'description': (
                'Змінити кількість порцій існуючої страви у кошику клієнта '
                '(наприклад, зменшити до 2 або збільшити). Обов’язково викликай '
                'цей інструмент, коли клієнт просить змінити/зменшити кількість! '
                'Якщо quantity=0, страва видаляється.'
            ),
            'parameters': {
                'type': 'object',
                'properties': {
                    'quantity': {
                        'type': 'integer',
                        'description': (
                            'Нова підсумкова кількість порцій '
                            '(якщо 0 — страва видаляється)'
                        ),
                    },
                    'dish_id': {
                        'type': 'integer',
                        'description': 'ID страви у кошику',
                    },
                    'dish_name': {
                        'type': 'string',
                        'description': (
                            'Назва страви у кошику '
                            "(наприклад: 'Піца Веганська з Артишоками')"
                        ),
                    },
                    'item_id': {
                        'type': 'integer',
                        'description': 'ID позиції у кошику (якщо відомий)',
                    },
                    'cart_item_id': {
                        'type': 'integer',
                        'description': (
                            'ID позиції CartItem у кошику (аліас для item_id)'
                        ),
                    },
                    'option_id': {
                        'type': 'integer',
                        'description': (
                            "ID опції страви для точного вибору позиції (необов'язково)"
                        ),
                    },
                    'option_name': {
                        'type': 'string',
                        'description': (
                            'Назва опції страви для точного вибору позиції '
                            "(необов'язково)"
                        ),
                    },
                },
                'required': ['quantity'],
            },
        },
    },
    {
        'type': 'function',
        'function': {
            'name': 'remove_from_cart',
            'description': (
                'Видалити позицію або страву з кошика клієнта за назвою '
                'dish_name, dish_id, item_id/cart_item_id або опцією.'
            ),
            'parameters': {
                'type': 'object',
                'properties': {
                    'dish_name': {
                        'type': 'string',
                        'description': (
                            'Назва страви для видалення з кошика '
                            "(наприклад: 'Піца Веганська')"
                        ),
                    },
                    'dish_id': {
                        'type': 'integer',
                        'description': 'ID страви для видалення, якщо відомий',
                    },
                    'item_id': {
                        'type': 'integer',
                        'description': 'ID позиції CartItem у кошику',
                    },
                    'cart_item_id': {
                        'type': 'integer',
                        'description': (
                            'ID позиції CartItem у кошику (аліас для item_id)'
                        ),
                    },
                    'option_id': {
                        'type': 'integer',
                        'description': (
                            "ID опції страви для точного вибору позиції (необов'язково)"
                        ),
                    },
                    'option_name': {
                        'type': 'string',
                        'description': (
                            'Назва опції страви для точного вибору позиції '
                            "(необов'язково)"
                        ),
                    },
                },
            },
        },
    },
    {
        'type': 'function',
        'function': {
            'name': 'view_cart',
            'description': (
                'Отримати поточний склад кошика клієнта (список страв, порції, '
                'опції, знижку за акцією, доставку та підсумкову суму).'
            ),
            'parameters': {
                'type': 'object',
                'properties': {},
            },
        },
    },
    {
        'type': 'function',
        'function': {
            'name': 'prepare_or_create_chat_order',
            'description': (
                'Оформити замовлення прямо у чаті з поточного кошика клієнта. '
                'Автоматично підставляє відомі імʼя, телефон, email і адресу '
                'з профілю або памʼяті клієнта; якщо бракує обовʼязкових даних — '
                'повертає missing_fields (запитай у клієнта лише їх). '
                'Застосовує найкращу активну акцію, створює замовлення DB-XXXX-XXXX '
                'і для ONLINE повертає платіжну картку Stripe Checkout.'
            ),
            'parameters': {
                'type': 'object',
                'properties': {
                    'customer_name': {
                        'type': 'string',
                        'description': "Ім'я отримувача замовлення",
                    },
                    'customer_phone': {
                        'type': 'string',
                        'description': 'Контактний номер телефону (+380...)',
                    },
                    'customer_email': {
                        'type': 'string',
                        'description': 'Email клієнта для надсилання PDF-чека',
                    },
                    'delivery_address': {
                        'type': 'string',
                        'description': 'Повна адреса доставки (місто, вулиця, будинок, кв.)',
                    },
                    'payment_method': {
                        'type': 'string',
                        'enum': ['ONLINE', 'CASH', 'CARD'],
                        'description': (
                            "Спосіб оплати: 'ONLINE' (картка/Apple Pay/Google Pay через Stripe), "
                            "'CASH' (готівкою курʼєру) або 'CARD' (терміналом курʼєру)"
                        ),
                    },
                    'notes': {
                        'type': 'string',
                        'description': "Коментар до замовлення (необов'язково)",
                    },
                    'confirm_saved_profile': {
                        'type': 'boolean',
                        'description': 'Підтвердження використання збережених реквізитів профілю',
                    },
                },
            },
        },
    },
    {
        'type': 'function',
        'function': {
            'name': 'submit_complaint_or_escalate',
            'description': (
                'Оформити скаргу або викликати чергового адміністратора ресторану. '
                'Автоматично підтягує вказаний order_id або останнє замовлення клієнта '
                '(номер, статус, точний час доставки delivered_at_kyiv, адресу, склад, '
                'суму), одразу створює тікет, переводить сесію в ESCALATED і передає '
                'всю інформацію та фото у пульт і Telegram Forum Topic.'
            ),
            'parameters': {
                'type': 'object',
                'properties': {
                    'reason': {
                        'type': 'string',
                        'enum': [
                            'COMPLAINT',
                            'ORDER_ISSUE',
                            'HUMAN_REQUESTED',
                            'BOT_CONFUSED',
                        ],
                        'description': (
                            "Причина звернення: 'COMPLAINT', 'ORDER_ISSUE', "
                            "'HUMAN_REQUESTED', 'BOT_CONFUSED'"
                        ),
                    },
                    'details': {
                        'type': 'string',
                        'description': (
                            'Опис проблеми або суті скарги клієнта (якщо вже відомі)'
                        ),
                    },
                    'order_id': {
                        'type': 'string',
                        'description': (
                            'Номер замовлення (#DB-XXXX-XXXX або числовий ID), якщо '
                            "клієнт його назвав (необов'язково — сервер підтягне останнє)"
                        ),
                    },
                    'customer_declined_photo': {
                        'type': 'boolean',
                        'description': (
                            'true, якщо клієнт явно повідомив, що не може або не хоче '
                            'надсилати фото'
                        ),
                    },
                    'customer_phone': {
                        'type': 'string',
                        'description': (
                            'Контактний телефон клієнта (якщо відомий або наданий)'
                        ),
                    },
                },
                'required': ['reason'],
            },
        },
    },
    {
        'type': 'function',
        'function': {
            'name': 'escalate_to_operator',
            'description': (
                'Аліас submit_complaint_or_escalate для виклику чергового '
                'адміністратора/оператора ресторану.'
            ),
            'parameters': {
                'type': 'object',
                'properties': {
                    'reason': {
                        'type': 'string',
                        'description': (
                            "Причина ескалації: 'COMPLAINT', 'ORDER_ISSUE', "
                            "'HUMAN_REQUESTED', 'BOT_CONFUSED'"
                        ),
                    },
                    'details': {
                        'type': 'string',
                        'description': (
                            'Стислий опис проблеми та суті звернення для персоналу'
                        ),
                    },
                    'order_id': {
                        'type': 'string',
                        'description': (
                            'Номер замовлення (наприклад: DB-0001 або 1042), '
                            'якщо відомий або згаданий клієнтом'
                        ),
                    },
                    'customer_declined_photo': {
                        'type': 'boolean',
                        'description': 'Чи відмовився клієнт надсилати фото',
                    },
                    'customer_phone': {
                        'type': 'string',
                        'description': (
                            'Контактний телефон клієнта (якщо відомий або наданий)'
                        ),
                    },
                },
                'required': ['reason', 'details'],
            },
        },
    },
]
