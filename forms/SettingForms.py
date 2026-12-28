from flask_wtf import FlaskForm
from wtforms import StringField, SubmitField, SelectField, PasswordField
from wtforms.validators import DataRequired


class SettingsForm(FlaskForm):
    put_enable = SelectField("Enable", validators=[DataRequired()], choices=[0, 1])
    auto_num2word = SelectField("Автоперевод чисел в текст", validators=[DataRequired()], choices=[0, 1])
    propertyMinLevel = StringField("Объект.Свойство минимального уровня сообщений")
    beep_file = StringField("Звук перед фразой")
    model_id = SelectField("Модель Silero", choices=[("v5_ru", "v5_ru"), ("v5_6_ru", "v5_6_ru"), ("v4_ru", "v4_ru")])
    speaker = SelectField("Голос", choices=["baya", "xenia", "kseniya", "aidar", "eugene"])
    sample_rate = SelectField("Частота синтеза", choices=["48000", "24000", "8000"])
    device = SelectField("Устройство", choices=["cpu", "cuda"])
    voice_worker_url = StringField("Адрес voice-worker")
    voice_worker_token = PasswordField("Токен voice-worker (пусто — не менять)")
    voice_worker_timeout = StringField("Таймаут voice-worker, сек (0.5–60)")
    submit = SubmitField("Submit")
  
