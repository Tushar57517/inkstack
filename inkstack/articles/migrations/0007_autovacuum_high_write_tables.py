from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("articles", "0006_article_publication_version_outboxevent_and_more"),
    ]

    operations = [
        migrations.RunSQL(
            sql="""
                ALTER TABLE articles_outboxevent SET (
                    autovacuum_vacuum_scale_factor = 0.05,
                    autovacuum_analyze_scale_factor = 0.02
                );
                ALTER TABLE articles_feedentry SET (
                    autovacuum_vacuum_scale_factor = 0.05,
                    autovacuum_analyze_scale_factor = 0.02
                );
                ALTER TABLE articles_processedevent SET (
                    autovacuum_vacuum_scale_factor = 0.10,
                    autovacuum_analyze_scale_factor = 0.05
                );
            """,
            reverse_sql="""
                ALTER TABLE articles_outboxevent RESET (
                    autovacuum_vacuum_scale_factor,
                    autovacuum_analyze_scale_factor
                );
                ALTER TABLE articles_feedentry RESET (
                    autovacuum_vacuum_scale_factor,
                    autovacuum_analyze_scale_factor
                );
                ALTER TABLE articles_processedevent RESET (
                    autovacuum_vacuum_scale_factor,
                    autovacuum_analyze_scale_factor
                );
            """,
        ),
    ]