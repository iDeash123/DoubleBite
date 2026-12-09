from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ('support', '0005_gemini_concierge_pro'),
    ]

    operations = [
        migrations.AddField(
            model_name='aiturnauditlog',
            name='reasoning_trace',
            field=models.TextField(
                blank=True,
                default='',
                verbose_name='Лог міркувань моделі',
            ),
        ),
        migrations.AddField(
            model_name='aiturnauditlog',
            name='execution_trace',
            field=models.JSONField(
                blank=True,
                default=list,
                verbose_name='Траса виконання кроків',
            ),
        ),
    ]
