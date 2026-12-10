from django import forms
from django.contrib.admin.helpers import ActionForm

from store.models import Category


class CategoryAdminForm(forms.ModelForm):
    class Meta:
        model = Category
        fields = "__all__"

    def clean(self):
        data = super().clean()
        if self.instance.pk and "_swap_photos" in self.data:
            if self.data["_swap_photos"] != self.instance.marketing_image.name:
                raise forms.ValidationError("Първата снимка е променена. Проверете снимките и опитайте отново.")
            if not data.get("marketing_image") or not data.get("hover_image"):
                raise forms.ValidationError("За размяна са нужни две снимки.")
        return data

    def save(self, commit=True):
        if self.instance.pk and "_swap_photos" in self.data and not self.errors:
            self.instance.marketing_image = self.cleaned_data["hover_image"]
            self.instance.hover_image = self.cleaned_data["marketing_image"]
            for field in ("marketing_image", "hover_image"):
                if field not in self.changed_data:
                    self.changed_data.append(field)
        return super().save(commit=commit)


class DuplicateProductForm(ActionForm):
    number_of_copies = forms.IntegerField(
        min_value=1,
        initial=1,
        required=False,
        widget=forms.NumberInput(attrs={"title": "How many copies?"}),
    )
