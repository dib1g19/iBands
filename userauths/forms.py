import re

from django_recaptcha.fields import ReCaptchaField
from django_recaptcha.widgets import ReCaptchaV2Checkbox
from django import forms
from django.contrib.auth.forms import UserCreationForm

from userauths.models import User

CAPTCHA_ERRORS = {
    "required": "Моля, потвърдете, че не сте робот.",
    "captcha_invalid": "Проверката не мина. Моля, опитайте отново.",
    "captcha_error": "Проверката не мина. Моля, опитайте отново.",
}


class UserRegisterForm(UserCreationForm):
    full_name = forms.CharField(
        label="Име и фамилия",
        max_length=255,
        widget=forms.TextInput(
            attrs={"class": "form-control", "autocomplete": "name"}
        ),
        required=True,
        error_messages={"max_length": "Името трябва да е до 255 символа."},
    )
    mobile = forms.CharField(
        label="Телефон",
        max_length=255,
        widget=forms.TextInput(
            attrs={"class": "form-control", "autocomplete": "tel", "inputmode": "tel"}
        ),
        required=True,
        error_messages={"max_length": "Телефонът трябва да е до 255 символа."},
    )
    email = forms.EmailField(
        label="Имейл",
        widget=forms.TextInput(
            attrs={"class": "form-control", "autocomplete": "email", "inputmode": "email"}
        ),
        required=True,
    )
    password1 = forms.CharField(
        label="Парола",
        strip=False,
        max_length=4096,
        widget=forms.PasswordInput(
            attrs={"class": "form-control", "autocomplete": "new-password"}
        ),
        required=True,
    )
    password2 = forms.CharField(
        label="Потвърдете паролата",
        strip=False,
        max_length=4096,
        widget=forms.PasswordInput(
            attrs={"class": "form-control", "autocomplete": "new-password"}
        ),
        required=True,
    )
    captcha = ReCaptchaField(
        widget=ReCaptchaV2Checkbox(attrs={"data-size": "compact"}),
        error_messages=CAPTCHA_ERRORS,
    )

    class Meta:
        model = User
        fields = ["full_name", "email", "mobile", "password1", "password2", "captcha"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["email"].widget.attrs.pop("autofocus", None)

    def clean_email(self):
        email = self.cleaned_data.get("email", "").strip().lower()
        if not email:
            raise forms.ValidationError("Имейл адресът е задължителен.")
        if User.objects.filter(email__iexact=email).exists():
            raise forms.ValidationError("Този имейл вече е регистриран.")
        return email

    def clean_full_name(self):
        full_name = " ".join((self.cleaned_data.get("full_name") or "").split())
        if len(full_name) < 2:
            raise forms.ValidationError("Моля, въведете име и фамилия.")
        return full_name

    def clean_mobile(self):
        mobile = (self.cleaned_data.get("mobile") or "").strip()
        if not mobile:
            raise forms.ValidationError("Моля, въведете телефон.")
        digits = re.sub(r"\D", "", mobile)
        if not 8 <= len(digits) <= 15:
            raise forms.ValidationError("Моля, въведете валиден телефонен номер.")
        if mobile.startswith("+"):
            return f"+{digits}"
        return digits


class LoginForm(forms.Form):
    email = forms.EmailField(
        max_length=254,
        widget=forms.TextInput(
            attrs={
                "class": "form-control",
                "autocomplete": "username",
                "inputmode": "email",
            }
        ),
        required=True,
        error_messages={
            "required": "Моля, въведете имейл адрес.",
            "invalid": "Моля, въведете валиден имейл адрес.",
        },
    )
    password = forms.CharField(
        strip=False,
        max_length=4096,
        widget=forms.PasswordInput(
            attrs={
                "class": "form-control",
                "autocomplete": "current-password",
            }
        ),
        required=True,
        error_messages={"required": "Моля, въведете парола."},
    )
    captcha = ReCaptchaField(
        widget=ReCaptchaV2Checkbox(attrs={"data-size": "compact"}),
        error_messages=CAPTCHA_ERRORS,
    )

    class Meta:
        model = User
        fields = ["email", "password", "captcha"]

    def clean_email(self):
        return (self.cleaned_data.get("email") or "").strip().lower()


class ContactForm(forms.Form):
    full_name = forms.CharField(
        label="Име",
        required=False,
        max_length=255,
        widget=forms.TextInput(
            attrs={"class": "form-control", "autocomplete": "name"}
        ),
    )
    email = forms.CharField(
        label="Имейл",
        required=False,
        max_length=255,
        widget=forms.TextInput(
            attrs={"class": "form-control", "autocomplete": "email", "inputmode": "email"}
        ),
    )
    subject = forms.CharField(
        label="Основание",
        required=False,
        max_length=255,
        widget=forms.TextInput(attrs={"class": "form-control"}),
    )
    message = forms.CharField(
        label="Съобщение",
        required=False,
        widget=forms.Textarea(attrs={"class": "form-control", "rows": 4}),
    )
    captcha = ReCaptchaField(
        widget=ReCaptchaV2Checkbox(attrs={"data-size": "compact"}),
        error_messages=CAPTCHA_ERRORS,
    )
