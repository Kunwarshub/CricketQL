from django.db import migrations, models


class Migration(migrations.Migration):
    """Turn HS from text such as "94*" into a number plus a not-out flag."""

    dependencies = [
        ('core', '0002_delete_players'),
    ]

    operations = [
        migrations.AddField(
            model_name='batting',
            name='HS_not_out',
            field=models.BooleanField(blank=True, null=True),
        ),
        migrations.RunSQL(
            sql="""
                UPDATE core_batting
                SET "HS_not_out" = "HS" LIKE '%*', "HS" = rtrim("HS", '*')
                WHERE "HS" IS NOT NULL
            """,
            reverse_sql="""
                UPDATE core_batting SET "HS" = "HS" || '*' WHERE "HS_not_out"
            """,
        ),
        migrations.AlterField(
            model_name='batting',
            name='HS',
            field=models.IntegerField(blank=True, null=True),
        ),
    ]
