from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ('orders', '0006_order_alphanumeric_receipt_and_chat_promo'),
    ]

    operations = [
        migrations.AddField(
            model_name='order',
            name='delivered_at',
            field=models.DateTimeField(
                blank=True,
                db_index=True,
                null=True,
                verbose_name='Час доставки',
            ),
        ),
    ]
