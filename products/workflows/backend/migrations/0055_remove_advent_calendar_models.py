from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("workflows", "0054_hogflowbatchjob_hog_flow_cascade"),
    ]

    operations = [
        migrations.SeparateDatabaseAndState(
            state_operations=[
                migrations.RemoveConstraint(
                    model_name="adventcalendaranswer",
                    name="workflows_advent_answer_user_day_unique",
                ),
                migrations.RemoveConstraint(
                    model_name="adventcalendardooropen",
                    name="workflows_advent_door_open_user_day_unique",
                ),
                migrations.DeleteModel(name="AdventCalendarAnswer"),
                migrations.DeleteModel(name="AdventCalendarDoorOpen"),
            ],
            database_operations=[],
        ),
    ]
