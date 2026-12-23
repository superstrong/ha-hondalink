# Start your Honda with Alexa

A personal Alexa skill that calls HondaLink directly. It does not need Home Assistant. It runs on your own Amazon developer and AWS accounts and is never published.

- "Alexa, ask my pilot to start"
- "Alexa, ask my pilot to turn off the car"

"Alexa, start my pilot" also starts the car, because Alexa opens the skill and opening it counts as a start request.

## Before you start

1. Start the car from the HondaLink app. If that fails, this skill will fail too. Honda lists HondaLink subscription services on the 2025 Pilot Touring, Elite, and Black Edition, not on the Sport, EX-L, or TrailSport. The Remote plan or trial must be active.
2. Check that this login flow works for your account. This signs in, lists your vehicles, and reads the last status Honda holds. It sends nothing to the car. If Honda refuses, it prints Honda's error code and the names of the fields in its answer, without private details. `--start` in place of `--check` asks for confirmation, then starts the real car.

   ```shell
   python3 alexa/lambda_function.py --check
   ```

   Get the VIN from the HondaLink app. The skill needs it later.

## Set up

### 1. Create the skill

1. Sign in to the [Alexa developer console](https://developer.amazon.com/alexa/console/ask) with the same Amazon account your Echo uses.
2. Create a skill named `My Pilot`: English (US), custom model, and "Provision your own" hosting. Start from scratch.
3. Under Interaction Model > JSON Editor, paste [`interaction_model.json`](interaction_model.json). Save and build.
4. Copy the skill ID, which starts with `amzn1.ask.skill`.

### 2. Create the Lambda function

1. In the [AWS Lambda console](https://us-east-1.console.aws.amazon.com/lambda/home?region=us-east-1), in US East (N. Virginia), create a function from scratch with the newest Python runtime.
2. Replace the contents of `lambda_function.py` with [`lambda_function.py`](lambda_function.py) and deploy.
3. Under Configuration > General configuration, set the timeout to 10 seconds. The default of 3 seconds is too short.
4. Under Configuration > Environment variables, add:

   | Name | Value |
   | --- | --- |
   | `HONDA_EMAIL` | HondaLink email |
   | `HONDA_PASSWORD` | HondaLink password |
   | `HONDA_PIN` | HondaLink remote PIN |
   | `HONDA_VIN` | VIN |
   | `VOICE_CODE` | Optional four-digit code Alexa asks for before starting the car. Do not reuse the Honda PIN. |

5. Add an Alexa Skills Kit trigger with skill ID verification on, and paste the skill ID. Without it, another skill could call the function.
6. Copy the function ARN.

### 3. Connect them

1. In the Alexa developer console, under Endpoint, choose AWS Lambda ARN, paste the ARN as the default region, and save.
2. On the Test tab, set testing to Development. Leave the skill unpublished.
3. If your Echo does not find it, enable it in the Alexa app under Skills & Games > Your Skills > Dev. On Alexa+, go through More > Alexa+ Store > Browse Alexa Skills and Games.
4. With the car parked outdoors, say "Alexa, ask my pilot to start."

## Good to know

- Alexa allows a skill eight seconds to answer, and the car can take longer. The usual answer is that Honda has the request, not that the engine is running.
- **Anyone near an Echo can start the car** unless `VOICE_CODE` is set. Never start it in a closed garage: exhaust can build up in the house.
- The skill only starts and stops the engine. It cannot unlock the doors.
- If Honda does not answer a start request, the skill says so and does not send it again.
- HondaLink's API is private. Honda can change or block it at any time.
- To shut the skill off, delete the Lambda function.

## Tests

The tests use a local stand-in for Honda's servers and never contact Honda.

```shell
python3 -m unittest discover -s alexa/tests
```
