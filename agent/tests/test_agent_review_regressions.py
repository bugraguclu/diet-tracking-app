import json
from unittest.mock import patch
from django.test import TestCase,override_settings
from tracker.assist import tools,checks,quality,tasks
from tracker.models import User,Profile,AiLog
from tracker.tests.test_assist import AI,reply

@override_settings(**AI,AI_RATE_LIMIT_PER_MINUTE=1000,AI_RATE_LIMIT_PER_HOUR=10000,WRITE_RATE_LIMIT=10000)
class ReviewRegressions(TestCase):
    def setUp(self):
        self.user=User.objects.create_user(username='review-regression',email='review-regression@example.invalid')
        Profile.objects.create(user=self.user,age=30,height=180,weight=80,sex='male',activity='light')
        self.client.force_login(self.user)
    def test_historical_weight_is_not_current(self):
        raw={'profile':{},'goal':{'goal':'lose','target_weight':70},'special_condition':False,'summary':'','questions':[]}
        with patch('tracker.assist.client.provider_post',return_value=reply(raw)):
            response=self.client.post('/api/ai/profile/',json.dumps({'message':'Eskiden kilom 90 idi, 70 kilo olmak istiyorum'}),content_type='application/json')
        self.assertEqual(response.status_code,200)
        self.assertNotIn('weight',response.json()['profile'])
        self.assertEqual(response.json()['plan']['weight'],80)
    def test_direct_answer_wins_over_earlier_weight(self):
        result,action=tools.execute(self.user,'update_profile',{'weight':76},tools.Turn(said=['76','80 kiloyum'],reply='Güncel kilon kaç?'))
        self.assertTrue(result['ok'],result)
        self.assertEqual(action['payload']['weight'],76)
        self.assertEqual(Profile.objects.get(user=self.user).weight,76)
    def test_correct_target_summary_is_retained(self):
        record,summary=tasks.with_summary(
            checks.trust.combine([]),'Hedef kilon 70 kg.','76 kiloyum, 70 kilo olmak istiyorum',{'weight':76,'target_weight':70,'goals':{}})
        self.assertEqual(summary,'Hedef kilon 70 kg.')
        self.assertFalse(record['needs_review'])
    def test_correct_proposal_is_not_counted_as_raw_error(self):
        text='Önerilen hedef kilon 70 kg. Önerilen günlük hedefin 1800 kcal.'
        context={'profile':{'target_weight':72},'daily_goals':{'calories':2200},'goal_proposal':{'target_weight':70,'goals':{'calories':1800}},'turn_actions':[{'kind':'set_goal','status':'proposed'}]}
        record,_=checks.coach_record(text,context,actions=context['turn_actions'])
        log=AiLog.objects.create(user=self.user,feature='coach',status='ok',context=context,result={'reply':text,'check':record},calls=[{'raw':text,'task':'coach_tools'}])
        metrics=quality.aggregate([log])[0]
        self.assertEqual(metrics['raw_errors'],0,metrics)
        self.assertEqual(metrics['corrected_error'],0,metrics)

    def test_tool_target_number_cannot_override_current_weight_source(self):
        context = {'current_weight': {'value': 76, 'source': 'text'}, 'profile': {'target_weight': 70}}
        record, text = checks.coach_record('Güncel kilon 70 kg.', context, known=[70, 76])
        self.assertEqual(text, 'Güncel kilon 76 kg.')
        self.assertTrue(record['needs_review'])
