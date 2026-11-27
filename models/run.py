import torch
from dqn import bloons_bot
from memory import ReplayMemory
from dataclasses import dataclass
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "harness"))
from bloons.env import ACTIONS, Bot


@dataclass
class Configuration:
    maxlen: int = 100000
    bacth_size: int = 64
    epsilon_init : float = 1.0
    epsilon_decay : float = 0.9999995
    epsilon_min : float = 0.05
    sync_rate : int = 128
    discount : float = 0.99
    learning_rate : float = 0.001
    optimize_rate : int = 32


config = Configuration()
maps, difficulties = Bot.options()
maps = maps[0:3]

device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
torch.set_default_device(device)
class Agent:

    def train(self):
        agent = bloons_bot()
        agent.init_params()
        target_agent = bloons_bot()
        target_agent.init_params()
        target_agent.load_state_dict(agent.state_dict()) 
        book = ReplayMemory(config.maxlen)
        step_count = 0
        e = config.epsilon_init

        #Loop over every map until we hit the threshold three times in a row 
        while True:
            win = True
            #Loop over every map 
            for x in maps:
                env = Bot(map_name= x, difficulty= 'medium', sell=False)
                env.h.new_game()
                current = env.state()    
                
                #Run one game and break if lose or win
                while True:
                    done = False
                    action = ""
                    legal_mask = list(env.actions().values())
                    legal = [n for n, ok in env.actions().items() if ok]
                    
                    
                    #Epsilon greedy determines if action is random or policy
                    rand = torch.rand(1, dtype=torch.float64)
                    if e > rand.item():
                        num = torch.randint(0, len(legal), size = (1,))
                        action = legal[num]
                        env.act(action)
                        action = ACTIONS.index(action)
                        next_state = env.state()
                        reward = env.take_reward()

                        
                    else:
                        #Get legal mask and dqn output
                        with torch.no_grad():
                            x = torch.tensor(current.to_vector())
                        output = agent(x)

                        #Mask the output to select highest legal q value    
                        i = 0
                        maxx = output[-1]
                            
                        for j in range(len(legal_mask)):
                            if legal_mask[j] and output[j] > maxx:
                                maxx = output[j]
                            
                        for i in range(len(legal_mask)):
                            if legal_mask[i] and output[i] == maxx:
                                break
                                
                        action = ACTIONS[i]
                        env.act(action)
                        action = i
                        next_state = env.state()
                        reward = env.take_reward()

                    #Exits the loop once the round is done
                    if next_state.outcome == 'loss':
                        done = True
                        book.append((torch.tensor(current.to_vector()), action, reward, torch.tensor(next_state.to_vector()), done, list(env.actions().values())))
                        current = env.state()
                        win = False
                        break

                    if next_state.outcome == 'win': 
                        done = True
                        book.append((torch.tensor(current.to_vector()), action, reward, torch.tensor(next_state.to_vector()), done, list(env.actions().values())))
                        break

                    
                    #Write to the replay memory then increment eplison and step count
                    book.append((torch.tensor(current.to_vector()), action, reward, torch.tensor(next_state.to_vector()), done, list(env.actions().values())))
                    e = max(e * config.epsilon_decay, config.epsilon_min)
                    step_count+=1
                    current = next_state

                    #Sync target and policy
                    if step_count % config.sync_rate == 0 :
                        target_agent.load_state_dict(agent.state_dict())

                    #Optimize the dqns
                    if step_count % config.optimize_rate == 0 and len(book) >= config.bacth_size:
                        agent.optimize(book.sample(config.bacth_size), agent, target_agent, config.discount)
            
            if win: break
        
        #Save Model weights for inference
        torch.save(agent.state_dict(), "model_weights.pth")
    
    
    
    '''
    def run(self):
            state = torch.load("model_weights.pth", weights_only=True)
            agent = bloons_bot()
            agent.load_state_dict(state)
            target_agent = bloons_bot()
            target_agent.init_params()
            target_agent.load_state_dict(agent.state_dict()) 
    
            step_count = 0
            env.h.new_game()
            book = ReplayMemory(config.maxlen)
            e = config.epsilon_init
            current = env.state()
    
            while True:
                done = False
                action = ""
                legal_mask = list(env.actions().values())
                legal = [n for n, ok in env.actions().items() if ok]
                
                
                #Epsilon greedy determines if action is random or policy
                rand = torch.rand(1, dtype=torch.float64)
                if e > rand.item():
                    num = torch.randint(0, len(legal), size = (1,))
                    action = legal[num]
                    env.act(action)
                    action = ACTIONS.index(action)
                    next_state = env.state()
                    reward = env.take_reward()
    
                    
                else:
                    #Get legal mask and dqn output
                    with torch.no_grad():
                        x = torch.tensor(current.to_vector())
                    output = agent(x)
    
                    #Mask the output to select highest legal q value    
                    i = 0
                    maxx = output[-1]
                        
                    for j in range(len(legal_mask)):
                        if legal_mask[j] and output[j] > maxx:
                            maxx = output[j]
                        
                    for i in range(len(legal_mask)):
                        if legal_mask[i] and output[i] == maxx:
                            break
                            
                    action = ACTIONS[i]
                    env.act(action)
                    action = i
                    next_state = env.state()
                    reward = env.take_reward()
    
                #Exits the loop once the round is done
                if next_state.outcome == 'loss':
                    done = True
                    book.append((torch.tensor(current.to_vector()), action, reward, torch.tensor(next_state.to_vector()), done, list(env.actions().values())))
                    env.restart()
                    current = env.state()
                    continue
    
                if next_state.outcome == 'win': 
                    done = True
                    book.append((torch.tensor(current.to_vector()), action, reward, torch.tensor(next_state.to_vector()), done, list(env.actions().values())))
                    break
    
                
                #Write to the replay memory then increment eplison and step count
                book.append((torch.tensor(current.to_vector()), action, reward, torch.tensor(next_state.to_vector()), done, list(env.actions().values())))
                e = max(e * config.epsilon_decay, config.epsilon_min)
                step_count+=1
                current = next_state
    
                #Sync target and policy
                if step_count % config.sync_rate == 0 :
                    target_agent.load_state_dict(agent.state_dict())
    
                #Optimize the dqns
                if step_count % config.optimize_rate == 0 and len(book) >= config.bacth_size:
                    agent.optimize(book.sample(config.bacth_size), agent, target_agent, config.discount)
                
            #Save Model weights for inference
            torch.save(agent.state_dict(), "model_weights.pth")
    '''



if __name__ == "__main__":
    Agent().train()