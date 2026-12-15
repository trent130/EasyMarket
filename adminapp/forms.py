# adminapp/forms.py
from django import forms
from django.contrib.auth.models import Group


class UserRoleForm(forms.Form):
    role = forms.ChoiceField()

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['role'].choices = [
            (group.name, group.name) for group in Group.objects.all()
        ]
