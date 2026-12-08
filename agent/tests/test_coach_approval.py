"""Profile, goal and targets are saved at once and undone from the chat; a question's numbers change
nothing. Cards stored for approval before (14 Oct) still apply once, atomically, until they go stale."""
import json
from datetime import timedelta
from unittest.mock import patch
import httpx
from django.test import TestCase, override_settings
from django.utils import timezone
from tracker.assist import client, proposals, registry
from tracker.assist.budget import job_budget
from tracker.services import APIError
from tracker.models import AssistantAction, ChatMessage, GoalHistory, Profile, User, WeightEntry
from tracker.tests.test_assist import AI, reply
from tracker.tests.test_coach_tools import calls


@override_settings(**AI, AI_RATE_LIMIT_PER_MINUTE=1000, AI_RATE_LIMIT_PER_HOUR=10000, WRITE_RATE_LIMIT=10000)
class CoachApprovalTests(TestCase):
    def setUp(self):
        self.user=User.objects.create_user(username='approve',email='approve@example.test')
        self.profile=Profile.objects.create(user=self.user)
        self.client.force_login(self.user)

    def post(self,data):
        return self.client.post('/api/ai/chat/',json.dumps(data),content_type='application/json')

    def turn(self,message,*answers):
        with patch('tracker.assist.client.provider_post',side_effect=list(answers)),patch('tracker.assist.client.time.sleep'):
            response=self.post({'message':message})
        self.assertEqual(response.status_code,200,response.content)
        return response.json()['messages'][-1]

    def decide(self,action,decision='apply'):
        return self.client.post(f'/api/ai/chat/actions/{action["id"]}/',json.dumps({'decision':decision}),content_type='application/json')

    def test_normal_questions_do_not_create_profile_or_goal_cards(self):
        for message,tool,params in [
            ('Bugün 82 kiloyum, kilo vermek için akşam ne yiyebilirim?','update_profile',{'weight':82}),
            ('150 kalori, kilo vermek için yeterli mi?','update_profile',{'height':150}),
            ('200 gram tavuk kilo vermek için uygun mu?','set_goal',{'goal':'lose'})]:
            row=self.turn(message,calls((tool,params)),reply('Akşam için önerilerim var.'))
            self.assertEqual(row['actions'],[])
        self.profile.refresh_from_db();self.assertIsNone(self.profile.weight);self.assertIsNone(self.profile.height)
        self.assertFalse(GoalHistory.objects.exists())

    def legacy_card(self, kind, title, payload):
        """A card proposed for approval before the coach saved these at once."""
        result, card = proposals.card(self.user, kind, title, ['Yaş: — → 34'], payload, {})
        message = ChatMessage.objects.create(user=self.user, role='assistant', content='Önerin hazır.')
        action = AssistantAction.objects.create(user=self.user, message=message, kind=kind, card=card['card'],
                                                payload=card['payload'], result=result, status='proposed')
        return {'id': str(action.pk)}

    def test_unitless_numbers_are_not_heights_but_direct_height_answer_is(self):
        row=self.turn('150 kalori',calls(('update_profile',{'height':150})),reply('Boyunu belirtir misin?'))
        self.assertEqual(row['actions'],[])
        row=self.turn('180',calls(('update_profile',{'height':180})),reply('Boyunu kaydettim.'))
        self.assertEqual((row['actions'][0]['status'],row['actions'][0]['undoable']),('applied',True))
        self.assertEqual(Profile.objects.get(user=self.user).height,180)

    def test_a_goal_waits_for_the_missing_profile_and_is_set_once_it_is_given(self):
        with patch('tracker.assist.client.provider_post',side_effect=[calls(('update_profile',{'weight':80})),
                   calls(('set_goal',{'target_weight':70})),reply('Yaşın, boyun, cinsiyetin ve hareket düzeyin?')]) as post, \
                patch('tracker.assist.client.time.sleep'):
            first=self.post({'message':'80 kiloyum ve 70 kilo olmak istiyorum'}).json()['messages'][-1]
        self.assertEqual([(a['kind'],a['status']) for a in first['actions']],[('update_profile','applied')])
        self.assertEqual(Profile.objects.get(user=self.user).weight,80)
        refused=json.loads(post.call_args_list[2].kwargs['json']['messages'][-1]['content'])
        self.assertFalse(refused['ok'])
        self.assertIn('Profilde eksik: yaş, cinsiyet, boy, hareket düzeyi',refused['error'])
        self.assertIn('aynı hedefle set_goal',refused['error'])
        self.assertFalse(GoalHistory.objects.exists())
        second=self.turn('30 yaşındayım, 180 cm boyum var, erkeğim, haftada üç gün spor yapıyorum.',
            calls(('update_profile',{'age':30,'height':180,'sex':'male','activity':'moderate','weekly_activity_days':3}),
                  ('set_goal',{'target_weight':70})),
            reply('Profilini ve hedefini kaydettim.'))
        self.assertEqual([a['title'] for a in second['actions']],['Profil güncellendi','Hedef kuruldu'])
        profile=Profile.objects.get(user=self.user)
        self.assertEqual((profile.age,profile.target_weight),(30,70))
        self.assertEqual(GoalHistory.objects.count(),1)

    def test_a_stale_card_from_before_is_not_applied(self):
        for mutation in ('profile','health','revision','new_session'):
            card=self.legacy_card('update_profile','Profil önerisi',{'profile':{'age':34}})
            if mutation=='profile': Profile.objects.filter(user=self.user).update(height=181)
            elif mutation=='health': Profile.objects.filter(user=self.user).update(health_profile={'life_stage':'none','gluten_free':True,'allergies':'fındık'})
            elif mutation=='revision': Profile.objects.filter(user=self.user).update(chat_revision=99)
            else: Profile.objects.filter(user=self.user).update(chat_started_at=timezone.now())
            response=self.decide(card)
            self.assertEqual(response.status_code,409,response.content)
            self.assertEqual(response.json()['error']['code'],'draft_changed')
            history=self.client.get('/api/ai/chat/').json()
            found=next(a for m in history['messages'] for a in m['actions'] if a['id']==card['id'])
            self.assertEqual(found['status'],'expired')
            self.assertIsNone(Profile.objects.get(user=self.user).age)
        # A card that is still current applies once, with undo.
        card=self.legacy_card('update_profile','Profil önerisi',{'profile':{'age':34}})
        self.assertEqual(self.decide(card).status_code,200)
        self.assertEqual(Profile.objects.get(user=self.user).age,34)
        self.assertEqual(self.decide(card).status_code,409)

    def test_unspecified_sex_keeps_the_health_profile(self):
        health={'life_stage':'none','lactose_intolerance':True,'allergies':'ceviz'}
        Profile.objects.filter(user=self.user).update(health_profile=health)
        row=self.turn('Profilimi güncelle, cinsiyetimi belirtmek istemiyorum.',
                      calls(('update_profile',{'sex':'unspecified'})),reply('Güncelledim.'))
        self.assertEqual(row['actions'][0]['status'],'applied')
        profile=Profile.objects.get(user=self.user)
        self.assertEqual(profile.sex,'unspecified');self.assertEqual(profile.health_profile,health)
        card=self.client.get('/api/ai/chat/').json()['messages'][-1]['actions'][0]
        self.assertTrue(card['undoable']);self.assertNotIn('button',card)

    def test_chat_clear_during_proposal_does_not_restore_it(self):
        def clear(*args,**kwargs):
            result,card=proposals.card(self.user,'update_profile','Profil',['Yaş 34'],{'profile':{'age':34}}, {})
            Profile.objects.filter(user=self.user).update(chat_revision=1)
            return {'reply':'Taslak hazır.','actions':[card],'check':{}}
        with patch('tracker.assist.tasks.coach_answer',side_effect=clear):
            response=self.post({'message':'34 yaşındayım'})
        self.assertEqual(response.status_code,409,response.content)
        self.assertFalse(ChatMessage.objects.exists());self.assertFalse(AssistantAction.objects.exists())
        self.assertIsNone(Profile.objects.get(user=self.user).age)

    def test_tool_truncated_refusal_empty_and_open_think_are_controlled(self):
        task=registry.TASKS['coach_tools']
        for reason,message,code in [('length',{'content':'','tool_calls':[{'id':'x','function':{'name':'update_profile','arguments':'{"age":'}}]},'ai_truncated'),
            ('stop',{'content':'<think>private'},'ai_invalid'),('stop',{'refusal':'no'},'ai_refusal')]:
            response=httpx.Response(200,json={'choices':[{'finish_reason':reason,'message':message}]})
            with job_budget(),patch('tracker.assist.client.provider_post',return_value=response),self.assertRaises(APIError) as caught:
                client.tool_round(task,[],[],deadline=None)
            self.assertEqual(caught.exception.code,code)
