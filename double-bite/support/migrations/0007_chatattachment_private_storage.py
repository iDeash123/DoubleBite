from django.db import migrations, models

import support.storage


class Migration(migrations.Migration):

    dependencies = [
        ('support', '0006_ai_reasoning_trace'),
    ]

    operations = [
        migrations.AlterField(
            model_name='chatattachment',
            name='file',
            field=models.ImageField(max_length=500, storage=support.storage.get_private_attachment_storage, upload_to='support_attachments/%Y/%m/', verbose_name='Файл зображення'),
        ),
    ]
